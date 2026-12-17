import type { APIRequestContext, APIResponse } from '@playwright/test';
import { applyAuth, withRateLimitRetry } from '../clients/BaseApiClient';
import { pollUntil } from '../../utils/poll';
import { sleep } from '../../utils/sleep';
import { TERMINAL_INGESTION_STATUSES, type IngestionDetail } from './IngestionRunner';

/**
 * Control of a running ingestion (pause, resume, cancel) and the per-connection concurrency setting, for the flows that
 * drive a run through the admin API. Requests go with the admin token and the tenant header, like the other admin calls.
 */

export type ControlAction = 'pause' | 'resume' | 'cancel';

const INGESTIONS = '/v1/admin/ingestions';
const SETTINGS = '/v1/admin/settings';
/** The server waits up to 30 s for the action (and for Temporal) before it answers. */
const CONTROL_TIMEOUT_MS = 90_000;

/**
 * The API closes an idle keep-alive connection after about 5 s. A request that reuses such a socket fails with
 * "socket hang up" before the server reads it, so a repeat is safe for an idempotent request (GET, PATCH).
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

/** One admin request for a tenant. Sends the body as JSON and returns the raw response (the caller checks the status). */
function adminFetch(
  request: APIRequestContext,
  tenant: string,
  method: 'GET' | 'PATCH' | 'POST',
  url: string,
  options: { data?: unknown; headers?: Record<string, string>; timeoutMs?: number } = {}
): Promise<APIResponse> {
  const { headers } = applyAuth({ auth: 'admin', headers: { 'X-Tenant-Id': tenant, ...options.headers } });
  const send = () => request.fetch(url, { method, headers, data: options.data, timeout: options.timeoutMs, failOnStatusCode: false });
  // POST (pause, resume, cancel, start) is never resent: a second pause would answer 409 for the first one's effect.
  const idempotent = method === 'GET' || method === 'PATCH';
  return withRateLimitRetry(() => (idempotent ? resendOnSocketDrop(send) : send()));
}

/** The ingestion detail, read with a resend on a dropped socket. Throws on any status other than 200. */
export async function readRun(request: APIRequestContext, tenant: string, ingestionId: string): Promise<IngestionDetail> {
  const response = await adminFetch(request, tenant, 'GET', `${INGESTIONS}/${ingestionId}`);
  if (response.status() !== 200) throw new Error(`get ingestion HTTP ${response.status()}: ${await response.text()}`);
  return (await response.json()) as IngestionDetail;
}

/**
 * Ids of the runs of one connection in a project, newest first. Used to find a run whose start answered an error but was
 * accepted anyway.
 */
export async function runIdsOf(request: APIRequestContext, tenant: string, projectId: string, connectionId: string): Promise<string[]> {
  const response = await adminFetch(request, tenant, 'GET', `${INGESTIONS}?project_id=${encodeURIComponent(projectId)}`);
  if (response.status() !== 200) throw new Error(`list ingestions HTTP ${response.status()}: ${await response.text()}`);
  const body = (await response.json()) as { items: Array<{ ingestion_id: string; connection_id: string }> };
  return body.items.filter((item) => item.connection_id === connectionId).map((item) => item.ingestion_id);
}

/**
 * POST pause | resume | cancel on a run. Returns the raw response: the caller decides what a 2xx or a 409 means. The API
 * answers 409 invalid_state when the run cannot take the action in its current status.
 */
export function controlIngestion(request: APIRequestContext, tenant: string, ingestionId: string, action: ControlAction): Promise<APIResponse> {
  return adminFetch(request, tenant, 'POST', `${INGESTIONS}/${ingestionId}/${action}`, { timeoutMs: CONTROL_TIMEOUT_MS });
}

/**
 * POST a new incremental run of a connection, raw (no retry on 409 already_running: a flow checks that answer itself).
 * The caller reads the status and the body.
 */
export function postStart(request: APIRequestContext, tenant: string, projectId: string, connectionId: string): Promise<APIResponse> {
  return adminFetch(request, tenant, 'POST', INGESTIONS, {
    data: { project_id: projectId, connection_id: connectionId, mode: 'incremental' },
    timeoutMs: CONTROL_TIMEOUT_MS
  });
}

/** POST retry-failures on a run: a new run of the failed items. The caller reads the status and the body. */
export function retryFailures(request: APIRequestContext, tenant: string, ingestionId: string): Promise<APIResponse> {
  return adminFetch(request, tenant, 'POST', `${INGESTIONS}/${ingestionId}/retry-failures`, { timeoutMs: CONTROL_TIMEOUT_MS });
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
  const level = encodeURIComponent(`connection:${projectId}/${connectionId}`);
  const response = await adminFetch(request, tenant, 'PATCH', `${SETTINGS}?level=${level}`, {
    data: { 'ingestion.concurrency': value },
    headers: { 'If-Match': '*' }
  });
  if (response.status() !== 200) throw new Error(`settings patch HTTP ${response.status()}: ${await response.text()}`);
}

/** Waits until the run reports one of the statuses. Returns its detail; throws with the last status when the time runs out. */
export function waitForStatus(request: APIRequestContext, tenant: string, ingestionId: string, statuses: string[], timeoutMs = 60_000): Promise<IngestionDetail> {
  return pollUntil(
    () => readRun(request, tenant, ingestionId),
    (detail) => statuses.includes(detail.status),
    timeoutMs,
    1_000,
    `${ingestionId} in ${statuses.join(' or ')}`
  );
}

/** Waits until the run has processed `atLeast` documents, or ends. Returns its detail. */
export function waitForProcessed(request: APIRequestContext, tenant: string, ingestionId: string, atLeast: number, timeoutMs = 120_000): Promise<IngestionDetail> {
  return pollUntil(
    () => readRun(request, tenant, ingestionId),
    (detail) => detail.counters.processed >= atLeast || TERMINAL_INGESTION_STATUSES.includes(detail.status),
    timeoutMs,
    1_000,
    `${ingestionId} processed >= ${atLeast}`
  );
}

/** Status and processed count of a run now. */
export async function runState(request: APIRequestContext, tenant: string, ingestionId: string): Promise<{ status: string; processed: number }> {
  const detail = await readRun(request, tenant, ingestionId);
  return { status: detail.status, processed: detail.counters.processed };
}
