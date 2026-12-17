import { expect, type APIRequestContext } from '@playwright/test';
import { call, type CallOptions } from '../clients/V2ApiClient';
import { expectMatchesSchema } from '../contract/OpenApiContract';
import { describeSourceWorkflow, describeWorkflow, TEMPORAL_STATUS_FOR_API } from '../../services/temporal/TemporalWorkflows';
import { sleep } from '../../utils/sleep';
import { listAllIngestionDocuments, processedRefs, type IngestionDocument } from './IngestionDocuments';

const PROJECTS = '/v1/admin/projects';
const INGESTIONS = '/v1/admin/ingestions';

/** Ingestion statuses after which the run no longer changes. */
export const TERMINAL_INGESTION_STATUSES = ['succeeded', 'failed', 'cancelled'];

export const DEFAULT_POLL_INTERVAL_MS = 500;
export const DEFAULT_POLL_LIMIT_MS = 15 * 60_000;

export type CallMethod = Parameters<typeof call>[1];

export type IngestionCounters = { discovered: number; processed: number; skipped: number; failed: number };

/** The ingestion detail fields the checks use. */
export type IngestionDetail = { status: string; workflow_id: string; run_id: string; counters: IngestionCounters };

export type IngestionObservation = { api: string; temporal: string | null };

/** An admin call scoped to one tenant (X-Tenant-Id header). Without a tenant no header is sent (the caller's default tenant). */
export function tenantAdminCall(
  request: APIRequestContext,
  tenant: string | undefined,
  method: CallMethod,
  urlPath: string,
  options: Omit<CallOptions, 'caller' | 'headers'> = {}
) {
  return call(request, method, urlPath, { ...options, caller: 'admin', headers: tenant === undefined ? {} : { 'X-Tenant-Id': tenant } });
}

/** Creates or updates a project. Throws on any status other than 200 or 201. */
export async function ensureProject(request: APIRequestContext, tenant: string | undefined, projectId: string, projectName: string): Promise<void> {
  const response = await tenantAdminCall(request, tenant, 'PUT', `${PROJECTS}/${projectId}`, { data: { project_name: projectName } });
  if (![200, 201].includes(response.status())) {
    throw new Error(`project upsert HTTP ${response.status()}: ${await response.text()}`);
  }
}

/** Creates or updates a connection of a project. Throws on any status other than 200 or 201. */
export async function ensureConnection(
  request: APIRequestContext,
  tenant: string | undefined,
  projectId: string,
  connectionId: string,
  body: unknown
): Promise<void> {
  const response = await tenantAdminCall(request, tenant, 'PUT', `${PROJECTS}/${projectId}/connections/${connectionId}`, { data: body });
  if (![200, 201].includes(response.status())) {
    throw new Error(`connection upsert HTTP ${response.status()}: ${await response.text()}`);
  }
}

/**
 * Starts an ingestion of a connection and returns its id and first status (queued). incremental reads what changed
 * since the last sync; force reprocesses every item.
 */
export async function startIngestion(
  request: APIRequestContext,
  tenant: string | undefined,
  projectId: string,
  connectionId: string,
  mode: 'incremental' | 'force' = 'incremental'
): Promise<{ ingestion_id: string; status: string }> {
  // A run can report a terminal status while the connection's sync lease is still held (TTL 5 s), so a start right
  // after the previous run answers 409 already_running. That is by design: wait and start again.
  let response = await tenantAdminCall(request, tenant, 'POST', INGESTIONS, {
    data: { project_id: projectId, connection_id: connectionId, mode }
  });
  for (let attempt = 0; attempt < 14 && response.status() === 409 && (await response.text()).includes('already_running'); attempt++) {
    await sleep(2_000);
    response = await tenantAdminCall(request, tenant, 'POST', INGESTIONS, {
      data: { project_id: projectId, connection_id: connectionId, mode }
    });
  }
  if (![201, 202].includes(response.status())) {
    throw new Error(`start ingestion HTTP ${response.status()}: ${await response.text()}`);
  }
  const run = (await response.json()) as { ingestion_id: string; status: string };
  await expectMatchesSchema(run, 'IngestionOut');
  return run;
}

/** The ingestion detail. Throws on any status other than 200. */
export async function getIngestion(request: APIRequestContext, tenant: string | undefined, ingestionId: string): Promise<IngestionDetail> {
  const response = await tenantAdminCall(request, tenant, 'GET', `${INGESTIONS}/${ingestionId}`);
  if (response.status() !== 200) throw new Error(`get ingestion HTTP ${response.status()}: ${await response.text()}`);
  return (await response.json()) as IngestionDetail;
}

/**
 * Temporal status of an ingestion's workflow, or null while Temporal does not know the workflow.
 * Pass the workflow_id the API returned for a retry (harborrag-retry:<id>); without it the source workflow is read.
 */
export async function temporalStatus(request: APIRequestContext, ingestionId: string, workflowId?: string): Promise<string | null> {
  const described = workflowId
    ? await describeWorkflow(request, workflowId)
    : await describeSourceWorkflow(request, ingestionId);
  return described?.status ?? null;
}

/**
 * True when the Temporal status fits the API status. queued may show no workflow yet (Temporal lags the POST),
 * so null is accepted for queued only; every other status must show the mapped Temporal status.
 */
export function temporalConsistent(apiStatus: string, temporal: string | null): boolean {
  if (apiStatus === 'queued' && temporal === null) return true;
  return temporal === TEMPORAL_STATUS_FOR_API[apiStatus];
}

/**
 * Settles a pair that did not fit when it was read. Returns true when the pair is acceptable, false when it is a
 * real mismatch. Two things make a pair acceptable:
 *  - the API moved on to another status (the read landed between two transitions), or
 *  - Temporal catches up with the API status within the timeout (Temporal can lag the API, e.g. after succeeded).
 * Only a pair where the API still reports the same status and Temporal never fits within the timeout is a failure.
 */
export async function settlePair(
  request: APIRequestContext,
  tenant: string,
  ingestionId: string,
  pair: IngestionObservation,
  timeoutMs = 30_000
): Promise<boolean> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const again = await getIngestion(request, tenant, ingestionId);
    if (again.status !== pair.api) return true;
    if (temporalConsistent(pair.api, await temporalStatus(request, ingestionId))) return true;
    if (Date.now() >= deadline) return false;
    await sleep(DEFAULT_POLL_INTERVAL_MS);
  }
}

/**
 * Temporal status right after the start. Temporal can lag the POST, so a null answer is retried until the
 * workflow appears or the timeout passes (then null is returned and the caller reports it).
 */
export async function awaitTemporalStatus(request: APIRequestContext, ingestionId: string, timeoutMs = 30_000): Promise<string | null> {
  const deadline = Date.now() + timeoutMs;
  let status = await temporalStatus(request, ingestionId);
  while (status === null && Date.now() < deadline) {
    await sleep(DEFAULT_POLL_INTERVAL_MS);
    status = await temporalStatus(request, ingestionId);
  }
  return status;
}

/**
 * Polls the ingestion until it is terminal or the limit passes. Each observation pairs the API status with the
 * Temporal status of the same run's workflow. `onNewStatus` is called for each status that differs from the previous one.
 */
export async function pollUntilTerminal(
  request: APIRequestContext,
  tenant: string,
  ingestionId: string,
  initialStatus: string,
  options: { intervalMs?: number; limitMs?: number; onNewStatus?: (status: string) => void } = {}
): Promise<{ observed: IngestionObservation[]; final?: IngestionDetail; current: string }> {
  const intervalMs = options.intervalMs ?? DEFAULT_POLL_INTERVAL_MS;
  const deadline = Date.now() + (options.limitMs ?? DEFAULT_POLL_LIMIT_MS);

  const observed: IngestionObservation[] = [{ api: initialStatus, temporal: await awaitTemporalStatus(request, ingestionId) }];
  let current = initialStatus;
  let final: IngestionDetail | undefined;
  let lastReported = initialStatus;

  while (!TERMINAL_INGESTION_STATUSES.includes(current) && Date.now() < deadline) {
    await sleep(intervalMs);
    final = await getIngestion(request, tenant, ingestionId);
    current = final.status;
    observed.push({ api: current, temporal: await temporalStatus(request, ingestionId) });
    if (current !== lastReported) {
      lastReported = current;
      options.onNewStatus?.(current);
    }
  }
  return { observed, final, current };
}

export type IngestionRunResult = {
  ingestionId: string;
  /** Last status seen; a terminal status unless the poll limit passed. */
  current: string;
  detail: IngestionDetail;
  documents: IngestionDocument[];
};

/** What a step of an incremental spec keeps of one run. */
export type IngestionStepRecord = { ingestionId: string; processed: string[]; documents: number; counters: IngestionCounters };

/**
 * One run of a step: runIngestionOnce, then checks that the run ends SUCCESS. Returns what the later checks compare:
 * the refs processed by this run (sorted), the document count and the counters.
 */
export async function runIngestionStep(
  request: APIRequestContext,
  tenant: string,
  label: string,
  options: Parameters<typeof runIngestionOnce>[2]
): Promise<IngestionStepRecord> {
  const run = await runIngestionOnce(request, tenant, options);
  expect(run.current, `${label} run ends SUCCESS`).toBe('succeeded');
  return {
    ingestionId: run.ingestionId,
    processed: processedRefs(run.documents),
    documents: run.documents.length,
    counters: run.detail.counters
  };
}

/**
 * One full ingestion: upserts the project and the connection, starts the run, polls until it is terminal, then reads
 * the detail and the documents. Assertions stay with the caller. connectionBody is the body of the connection upsert.
 */
export async function runIngestionOnce(
  request: APIRequestContext,
  tenant: string,
  options: {
    projectId: string;
    projectName: string;
    connectionId: string;
    connectionBody: unknown;
    mode: 'incremental' | 'force';
    limitMs?: number;
  }
): Promise<IngestionRunResult> {
  await ensureProject(request, tenant, options.projectId, options.projectName);
  await ensureConnection(request, tenant, options.projectId, options.connectionId, options.connectionBody);

  const run = await startIngestion(request, tenant, options.projectId, options.connectionId, options.mode);
  const { current } = await pollUntilTerminal(request, tenant, run.ingestion_id, run.status, { limitMs: options.limitMs });
  const detail = await getIngestion(request, tenant, run.ingestion_id);
  const documents = await listAllIngestionDocuments(request, tenant, run.ingestion_id);
  return { ingestionId: run.ingestion_id, current, detail, documents };
}

/** Runs of a project that have not finished (queued, running or paused). */
export async function openRuns(request: APIRequestContext, tenant: string, projectId: string): Promise<Array<{ ingestion_id: string; status: string }>> {
  const response = await tenantAdminCall(request, tenant, 'GET', INGESTIONS, { query: { project_id: projectId, limit: 100 } });
  if (response.status() !== 200) throw new Error(`list ingestions HTTP ${response.status()}: ${await response.text()}`);
  const body = (await response.json()) as { items: Array<{ ingestion_id: string; status: string }> };
  return body.items.filter((run) => !TERMINAL_INGESTION_STATUSES.includes(run.status));
}

/**
 * Teardown: cancels the open runs of the project, then deletes it with `cascade=true` (connections, documents,
 * Qdrant points, graph nodes). DELETE answers 409 while a run is still open, so it is retried until the timeout.
 * Never throws: it returns a summary so a failed cleanup does not hide the test result.
 */
export async function cleanupProject(
  request: APIRequestContext,
  tenant: string,
  projectId: string,
  timeoutMs = 300_000
): Promise<{ project: string; cancelled: string[]; deleted: boolean; lastStatus?: number; error?: string }> {
  const summary: { project: string; cancelled: string[]; deleted: boolean; lastStatus?: number; error?: string } = {
    project: projectId,
    cancelled: [],
    deleted: false
  };
  const deadline = Date.now() + timeoutMs;
  try {
    for (const run of await openRuns(request, tenant, projectId)) {
      await tenantAdminCall(request, tenant, 'POST', `${INGESTIONS}/${run.ingestion_id}/cancel`);
      summary.cancelled.push(run.ingestion_id);
    }
    while (Date.now() < deadline) {
      const response = await tenantAdminCall(request, tenant, 'DELETE', `${PROJECTS}/${projectId}`, { query: { cascade: 'true' } });
      summary.lastStatus = response.status();
      if ([200, 202, 204, 404].includes(response.status())) {
        summary.deleted = true;
        return summary;
      }
      await sleep(5_000);
    }
  } catch (error) {
    summary.error = String(error).slice(0, 200);
  }
  return summary;
}
