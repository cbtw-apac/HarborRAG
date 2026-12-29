import type { APIRequestContext, APIResponse } from '@playwright/test';
import { pollUntil } from '../../utils/poll';
import { sleep } from '../../utils/sleep';
import { call } from '../clients/V2ApiClient';
import { getIngestion, tenantAdminCall, TERMINAL_INGESTION_STATUSES, type IngestionDetail } from './IngestionRunner';
import { pendingWork } from '../../services/temporal/TemporalPendingWork';

const INGESTIONS = '/v1/admin/ingestions';
const SETTINGS = '/v1/admin/settings';
/** The server waits up to 30 s for a control action (and for Temporal) before it answers. */
const CONTROL_TIMEOUT_MS = 90_000;

/**
 * The API closes an idle keep-alive connection after about 5 s. A request that reuses such a socket fails with
 * "socket hang up" before the server reads it, so a repeat is safe for an idempotent request (GET, PATCH).
 * A POST is never resent: a second pause would answer 409 for the first one's effect.
 */
const TRANSIENT_SOCKET = /socket hang up|ECONNRESET/;

async function resendOnSocketDrop(send: () => Promise<APIResponse>, attempts = 3): Promise<APIResponse> {
  for (let attempt = 1; ; attempt++) {
    try {
      return await send();
    } catch (error) {
      if (attempt >= attempts || !TRANSIENT_SOCKET.test(String(error))) throw error;
      await sleep(1_000);
    }
  }
}

/** Setting that caps the documents one run processes at once (default 8). Read when a run starts. */
export const CONCURRENCY_KEY = 'ingestion.concurrency';

export type ControlAction = 'pause' | 'resume' | 'cancel';

/** Pause, resume or cancel one run through the API. Returns the raw response: the caller asserts the status. */
export function controlIngestion(
  request: APIRequestContext,
  tenant: string | undefined,
  ingestionId: string,
  action: ControlAction
): Promise<APIResponse> {
  return tenantAdminCall(request, tenant, 'POST', `${INGESTIONS}/${ingestionId}/${action}`, { timeout: CONTROL_TIMEOUT_MS });
}

/** The ingestion detail, read with a resend on a dropped socket. Throws on any status other than 200. */
export async function readRun(request: APIRequestContext, tenant: string, ingestionId: string): Promise<IngestionDetail> {
  const response = await resendOnSocketDrop(() => tenantAdminCall(request, tenant, 'GET', `${INGESTIONS}/${ingestionId}`));
  if (response.status() !== 200) throw new Error(`get ingestion HTTP ${response.status()}: ${await response.text()}`);
  return (await response.json()) as IngestionDetail;
}

/** Status and processed count of a run now. */
export async function runState(request: APIRequestContext, tenant: string, ingestionId: string): Promise<{ status: string; processed: number }> {
  const detail = await readRun(request, tenant, ingestionId);
  return { status: detail.status, processed: detail.counters.processed };
}

/**
 * Ids of the runs of one connection in a project, newest first. Used to find a run whose start answered an error but was
 * accepted anyway.
 */
export async function runIdsOf(request: APIRequestContext, tenant: string, projectId: string, connectionId: string): Promise<string[]> {
  const response = await resendOnSocketDrop(() =>
    tenantAdminCall(request, tenant, 'GET', INGESTIONS, { query: { project_id: projectId } })
  );
  if (response.status() !== 200) throw new Error(`list ingestions HTTP ${response.status()}: ${await response.text()}`);
  const body = (await response.json()) as { items: Array<{ ingestion_id: string; connection_id: string }> };
  return body.items.filter((item) => item.connection_id === connectionId).map((item) => item.ingestion_id);
}

/**
 * POST a new incremental run of a connection, raw (no retry on 409 already_running: a flow checks that answer itself).
 * The caller reads the status and the body.
 */
export function postStart(request: APIRequestContext, tenant: string, projectId: string, connectionId: string): Promise<APIResponse> {
  return tenantAdminCall(request, tenant, 'POST', INGESTIONS, {
    data: { project_id: projectId, connection_id: connectionId, mode: 'incremental' },
    timeout: CONTROL_TIMEOUT_MS
  });
}

/** POST retry-failures on a run: a new run of the failed items. The caller reads the status and the body. */
export function retryFailures(request: APIRequestContext, tenant: string, ingestionId: string): Promise<APIResponse> {
  return tenantAdminCall(request, tenant, 'POST', `${INGESTIONS}/${ingestionId}/retry-failures`, { timeout: CONTROL_TIMEOUT_MS });
}

/**
 * Sets ingestion.concurrency of one connection (the ticket's --document-concurrency). null removes the override.
 * Throws unless the API answers 200.
 */
export async function setConnectionConcurrency(
  request: APIRequestContext,
  tenant: string,
  projectId: string,
  connectionId: string,
  value: number | null
): Promise<void> {
  const response = await resendOnSocketDrop(() =>
    call(request, 'PATCH', SETTINGS, {
      caller: 'admin',
      headers: { 'X-Tenant-Id': tenant, 'If-Match': '*' },
      query: { level: `connection:${projectId}/${connectionId}` },
      data: { [CONCURRENCY_KEY]: value }
    })
  );
  if (response.status() !== 200) throw new Error(`settings patch HTTP ${response.status()}: ${await response.text()}`);
}

/**
 * Sets (or with null removes) the tenant's document concurrency for the next ingestion. A tenant without the override
 * uses the default of 8, which finishes 26 small pages too fast to pause, so the flow sets 1.
 */
export async function setTenantConcurrency(request: APIRequestContext, tenant: string, value: number | null): Promise<void> {
  // PATCH needs the ETag of the level it changes (If-Match), so read it first.
  const read = await tenantAdminCall(request, tenant, 'GET', SETTINGS, { query: { level: 'tenant' } });
  if (read.status() !== 200) throw new Error(`read settings HTTP ${read.status()}: ${await read.text()}`);
  const etag = read.headers()['etag'];
  if (!etag) throw new Error('settings read returned no ETag');
  const response = await call(request, 'PATCH', SETTINGS, {
    caller: 'admin',
    headers: { 'X-Tenant-Id': tenant, 'If-Match': etag },
    query: { level: 'tenant' },
    data: { [CONCURRENCY_KEY]: value }
  });
  if (response.status() !== 200) throw new Error(`set ${CONCURRENCY_KEY} HTTP ${response.status()}: ${await response.text()}`);
}

/**
 * Polls the run until its status is one of `statuses`, or the limit passes. Returns the last detail read. A run that
 * reaches a terminal status other than the wanted ones stops the wait at once, so the caller sees the real status.
 */
export async function waitForStatus(
  request: APIRequestContext,
  tenant: string,
  ingestionId: string,
  statuses: string[],
  options: { limitMs?: number; intervalMs?: number; terminal?: string[] } = {}
): Promise<IngestionDetail> {
  const deadline = Date.now() + (options.limitMs ?? 60_000);
  const terminal = options.terminal ?? ['succeeded', 'failed', 'cancelled'];
  let detail = await getIngestion(request, tenant, ingestionId);
  while (!statuses.includes(detail.status) && !terminal.includes(detail.status) && Date.now() < deadline) {
    await sleep(options.intervalMs ?? 500);
    detail = await getIngestion(request, tenant, ingestionId);
  }
  return detail;
}

/**
 * Polls the run until it has processed at least `minProcessed` documents and is still RUNNING, or the limit passes.
 * Used before a pause or a cancel, so the action lands while the run is in progress.
 */
export async function waitForProgress(
  request: APIRequestContext,
  tenant: string,
  ingestionId: string,
  minProcessed: number,
  limitMs = 5 * 60_000
): Promise<IngestionDetail> {
  const deadline = Date.now() + limitMs;
  let detail = await getIngestion(request, tenant, ingestionId);
  while (!(detail.counters.processed >= minProcessed && detail.status === 'running') && detail.status !== 'succeeded' && Date.now() < deadline) {
    await sleep(500);
    detail = await getIngestion(request, tenant, ingestionId);
  }
  return detail;
}

/**
 * Waits until a paused run has no activity in flight anywhere in its workflow tree, read on two consecutive polls. A pause is applied after the documents in flight finish, so counts
 * can still move right after the paused status; this waits for that work to finish. Throws at the limit, so the caller
 * never builds a baseline while work is open.
 */
export async function waitForQuiescent(
  request: APIRequestContext,
  tenant: string,
  ingestionId: string,
  options: { limitMs?: number; intervalMs?: number } = {}
): Promise<IngestionDetail> {
  const limitMs = options.limitMs ?? 5 * 60_000;
  const intervalMs = options.intervalMs ?? 5_000;
  const deadline = Date.now() + limitMs;

  let first = true;
  let idleReads = 0;
  for (;;) {
    const detail = await getIngestion(request, tenant, ingestionId);
    const work = await pendingWork(request, ingestionId);
    if (first) {
      console.log(`pending work at first read: ${JSON.stringify(work)} (status ${detail.status})`);
      first = false;
    }
    idleReads = work.activities === 0 ? idleReads + 1 : 0;
    if (idleReads >= 2) return detail;
    if (Date.now() >= deadline) throw new Error(`run ${ingestionId} still has work in flight after ${limitMs} ms: ${JSON.stringify(work)}`);
    await sleep(intervalMs);
  }
}

/**
 * Like waitForStatus, but throws when the time runs out, with the last status. A terminal status does not end the wait.
 */
export function expectStatus(request: APIRequestContext, tenant: string, ingestionId: string, statuses: string[], timeoutMs = 60_000): Promise<IngestionDetail> {
  return pollUntil(
    () => readRun(request, tenant, ingestionId),
    (detail) => statuses.includes(detail.status),
    timeoutMs,
    1_000,
    `${ingestionId} in ${statuses.join(' or ')}`
  );
}

/** Waits until the run has processed `atLeast` documents, or ends. Returns its detail; throws when the time runs out. */
export function waitForProcessed(request: APIRequestContext, tenant: string, ingestionId: string, atLeast: number, timeoutMs = 120_000): Promise<IngestionDetail> {
  return pollUntil(
    () => readRun(request, tenant, ingestionId),
    (detail) => detail.counters.processed >= atLeast || TERMINAL_INGESTION_STATUSES.includes(detail.status),
    timeoutMs,
    1_000,
    `${ingestionId} processed >= ${atLeast}`
  );
}
