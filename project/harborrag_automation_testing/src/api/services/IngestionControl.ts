import type { APIRequestContext, APIResponse } from '@playwright/test';
import { sleep } from '../../utils/sleep';
import { call } from '../clients/V2ApiClient';
import { getIngestion, tenantAdminCall, type IngestionDetail } from './IngestionRunner';
import { pendingWork } from '../../services/temporal/TemporalPendingWork';

const INGESTIONS = '/v1/admin/ingestions';
const SETTINGS = '/v1/admin/settings';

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
  return tenantAdminCall(request, tenant, 'POST', `${INGESTIONS}/${ingestionId}/${action}`);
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
