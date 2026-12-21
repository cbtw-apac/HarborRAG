// HARBORRAG-1360 (E2E-FLOW-SP-03): SharePoint (120 files) -> ingestion -> pause -> resume -> pause/resume checks -> kill
// worker -> SUCCESS -> incremental with pause/resume -> cancel from PAUSED and from RUNNING -> rerun.
//
// One tenant (DEFAULT). The ticket's tenants A, B and C are runs in that tenant, each with its own project (scope a, b, c).
// Every count and keyword check uses the documents of the run it checks, because the tenant is shared.
//
// Deviations from the ticket:
//   - The ticket says PENDING; the API statuses are lowercase, as the API returns them: queued, running, paused, succeeded,
//     failed and cancelled. Document concurrency is the tenant default (no override).
//   - "Rejected" means HTTP >= 400; the exact message text (for example "The ingestion task is already complete.") is
//     not asserted because the API message format is not confirmed.
//   - Step 17 checks that the rerun lists exactly the items processed before the cancel as SKIPPED.
//   - Steps 5, 9 and 12 are manual (restart server and worker, kill the worker, edit 10 files in bulk_work); they skip
//     with that reason. Step 12's incremental run is covered by the manual steps.
//   - bulk_work is not in the test data yet (the ticket's copy of 09_bulk); the flow skips the first run until it exists.
//
// Environment (names only; values stay in .env): SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID, MICROSOFT_CLIENT_ID (device_code
// sign-in done by the tester before the run), HARBORRAG_MCP_URL and HARBORRAG_MCP_READER_KEY (MCP checks).

import { test, expect, type APIRequestContext, type APIResponse } from '@playwright/test';
import { controlIngestion } from '../../../../../src/api/services/IngestionControl';
import { getIngestion, type IngestionDetail } from '../../../../../src/api/services/IngestionRunner';
import { listAllIngestionDocuments } from '../../../../../src/api/services/IngestionDocuments';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { createRunContext } from '../../../../../src/e2e/RunContext';
import {
  SHAREPOINT_DATA,
  expectFoundInRun,
  runDocuments,
  sharePointEnv,
  startSharePointRun,
  type SharePointRun
} from '../../../../../src/e2e/SharePointFlow';
import { openMcpReader } from '../../../../../src/services/mcp/McpReaders';

const CONNECTION_ID = 'sharepoint-main-1360';
const BULK_ROOT = `${SHAREPOINT_DATA}/bulk_work`;
const BULK_COUNT = 120;
const EARLY_KEY = 'LOC-BULK-0001';
const LAST_KEY = 'LOC-BULK-0120';
const RUN_LIMIT_MS = 60 * 60_000;
const SHORT_LIMIT_MS = 60_000;
const POLL_MS = 2_000;
const TERMINAL = ['succeeded', 'failed', 'cancelled'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

type RunKey = 'a' | 'b' | 'c' | 'cRerun';
type State = {
  runs: Partial<Record<RunKey, SharePointRun>>;
  processedAtPause?: number;
  processedAtCancelB?: number;
  processedAtCancelC?: number;
};
const { runId, state, save } = createRunContext<State>('e2e-sharepoint-1360', () => ({ runs: {} }));

const env = sharePointEnv();
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** Polls the run until the predicate holds or the limit passes. Returns the last detail. */
async function waitFor(
  request: APIRequestContext,
  run: SharePointRun,
  predicate: (detail: IngestionDetail) => boolean,
  limitMs: number
): Promise<IngestionDetail> {
  const deadline = Date.now() + limitMs;
  let detail = await getIngestion(request, run.tenant, run.ingestionId);
  while (!predicate(detail) && Date.now() < deadline) {
    await sleep(POLL_MS);
    detail = await getIngestion(request, run.tenant, run.ingestionId);
  }
  return detail;
}

const isTerminal = (detail: IngestionDetail) => TERMINAL.includes(detail.status);

function expectAccepted(response: APIResponse, step: string): void {
  expect(response.status(), `${step}: the command is accepted`).toBeLessThan(300);
}

function expectRejected(response: APIResponse, step: string): void {
  expect(response.status(), `${step}: the command is rejected`).toBeGreaterThanOrEqual(400);
}

test.describe('HARBORRAG-1360 SharePoint -> pause, resume and cancel E2E', { tag: ['@HARBORRAG-1360', '@e2e', '@sharepoint'] }, () => {
  test.beforeAll(() => {
    if (!env.configured && process.env.CI) throw new Error('SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID and MICROSOFT_CLIENT_ID must be set on CI');
  });

  test.beforeEach(() => {
    test.skip(!env.configured, 'SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID and MICROSOFT_CLIENT_ID must be set in .env');
  });

  test('Step 1 Start run A (tenant A) and wait for RUNNING; processed count is above 0', { tag: '@step-1' }, async ({ request }) => {
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    const run = await startSharePointRun(request, { connectionId: CONNECTION_ID, scope: 'a', runId, rootPath: BULK_ROOT });
    const detail = await waitFor(request, run, (d) => (d.status === 'running' && d.counters.processed > 0) || isTerminal(d), SHORT_LIMIT_MS);
    state.runs.a = { ...run, status: detail.status };
    save();

    expect(detail.status, 'run A is RUNNING').toBe('running');
    expect(detail.counters.processed, 'processed count is above 0').toBeGreaterThan(0);
  });

  test('Step 2 Pause run A: state is PAUSED and the pause is accepted', { tag: '@step-2' }, async ({ request }) => {
    test.skip(!state.runs.a, 'step 1 must start run A first');
    const run = state.runs.a!;
    expectAccepted(await controlIngestion(request, run.tenant, run.ingestionId, 'pause'), 'step 2');

    const detail = await waitFor(request, run, (d) => d.status === 'paused', SHORT_LIMIT_MS);
    expect(detail.status, 'run A is PAUSED').toBe('paused');
  });

  test('Step 3 While PAUSED no new work: processed count is the same after 60 seconds; the early item is found, the last is not', { tag: '@step-3' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(!state.runs.a, 'step 1 must start run A first');
    const run = state.runs.a!;

    const first = await getIngestion(request, run.tenant, run.ingestionId);
    expect(first.status, 'run A is still PAUSED').toBe('paused');
    await sleep(SHORT_LIMIT_MS);
    const second = await getIngestion(request, run.tenant, run.ingestionId);
    expect(second.counters.processed, 'the processed count does not change while PAUSED').toBe(first.counters.processed);
    state.processedAtPause = second.counters.processed;
    save();

    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, run, EARLY_KEY, true);
    await expectFoundInRun(mcp, request, run, LAST_KEY, false);
  });

  test('Step 4 Pause run A again: the second pause is rejected and the state stays PAUSED', { tag: '@step-4' }, async ({ request }) => {
    test.skip(!state.runs.a, 'step 1 must start run A first');
    const run = state.runs.a!;
    expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'pause'), 'step 4');
    expect((await getIngestion(request, run.tenant, run.ingestionId)).status).toBe('paused');
  });

  test('Step 5 Restart the server and the Temporal worker: run A is still PAUSED and the processed count is unchanged', { tag: '@step-5' }, async () => {
    test.skip(true, 'Manual step: restart the server and the Temporal worker (the spec cannot restart services)');
  });

  test('Step 6 Resume run A: state is RUNNING and the processed count continues from the pause', { tag: '@step-6' }, async ({ request }) => {
    test.skip(!state.runs.a, 'step 1 must start run A first');
    const run = state.runs.a!;
    expectAccepted(await controlIngestion(request, run.tenant, run.ingestionId, 'resume'), 'step 6');

    const detail = await waitFor(request, run, (d) => d.status === 'running' || isTerminal(d), SHORT_LIMIT_MS);
    expect(detail.status, 'run A is RUNNING').toBe('running');
    expect(detail.counters.processed, 'the processed count does not reset').toBeGreaterThanOrEqual(state.processedAtPause ?? 0);
  });

  test('Step 7 Resume run A while RUNNING: the second resume is rejected', { tag: '@step-7' }, async ({ request }) => {
    test.skip(!state.runs.a, 'step 1 must start run A first');
    const run = state.runs.a!;
    expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'resume'), 'step 7');
    expect((await getIngestion(request, run.tenant, run.ingestionId)).status).toBe('running');
  });

  test('Step 8 Pause and resume run A again: the processed count is not lower than at the previous pause', { tag: '@step-8' }, async ({ request }) => {
    test.skip(!state.runs.a, 'step 1 must start run A first');
    const run = state.runs.a!;
    expectAccepted(await controlIngestion(request, run.tenant, run.ingestionId, 'pause'), 'step 8 pause');
    const paused = await waitFor(request, run, (d) => d.status === 'paused' || isTerminal(d), SHORT_LIMIT_MS);
    expect(paused.status, 'run A is PAUSED').toBe('paused');
    expect(paused.counters.processed, 'not lower than the previous pause').toBeGreaterThanOrEqual(state.processedAtPause ?? 0);

    expectAccepted(await controlIngestion(request, run.tenant, run.ingestionId, 'resume'), 'step 8 resume');
    const resumed = await waitFor(request, run, (d) => d.status === 'running' || isTerminal(d), SHORT_LIMIT_MS);
    expect(resumed.status, 'run A is RUNNING again').toBe('running');
  });

  test('Step 9 Stop the Temporal worker while RUNNING, start it again: the run continues without reprocessing', { tag: '@step-9' }, async () => {
    test.skip(true, 'Manual step: stop and start the Temporal worker container (the spec cannot stop services)');
  });

  test('Step 10 Run A ends SUCCESS: 120 documents with no duplicates; the last item is found', { tag: '@step-10' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(!state.runs.a, 'step 1 must start run A first');
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    const run = state.runs.a!;
    const detail = await waitFor(request, run, isTerminal, RUN_LIMIT_MS);
    state.runs.a = { ...run, status: detail.status };
    save();
    expect(detail.status, 'run A ends SUCCESS').toBe('succeeded');

    const documents = await runDocuments(request, run);
    expect(documents.length, `${BULK_COUNT} documents`).toBe(BULK_COUNT);
    expect(new Set(documents.map((doc) => doc.document_id)).size, 'no duplicates').toBe(BULK_COUNT);

    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, run, LAST_KEY, true);
  });

  test('Step 11 Pause, resume and cancel run A after it ended: each is rejected and run A stays SUCCESS', { tag: '@step-11' }, async ({ request }) => {
    test.skip(state.runs.a?.status !== 'succeeded', 'step 10 must end run A with SUCCESS first');
    const run = state.runs.a!;
    expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'pause'), 'step 11 pause');
    expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'resume'), 'step 11 resume');
    expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'cancel'), 'step 11 cancel');
    expect((await getIngestion(request, run.tenant, run.ingestionId)).status).toBe('succeeded');
  });

  test('Step 12 Incremental run after editing 10 files (Changed-Falcon-7001): only the 10 changed items are processed again', { tag: '@step-12' }, async () => {
    test.skip(true, 'Manual step: add Changed-Falcon-7001 to 10 files in bulk_work in SharePoint (the spec cannot edit SharePoint)');
  });

  test('Step 13 Run B: pause, resume, pause again, then cancel from PAUSED; state is CANCELLED', { tag: '@step-13' }, async ({ request }) => {
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    const run = await startSharePointRun(request, { connectionId: CONNECTION_ID, scope: 'b', runId, rootPath: BULK_ROOT });
    state.runs.b = { ...run, status: 'queued' };
    save();

    let detail = await waitFor(request, run, (d) => (d.status === 'running' && d.counters.processed > 0) || isTerminal(d), SHORT_LIMIT_MS);
    expect(detail.status, 'run B is RUNNING').toBe('running');

    expectAccepted(await controlIngestion(request, run.tenant, run.ingestionId, 'pause'), 'step 13 pause');
    detail = await waitFor(request, run, (d) => d.status === 'paused' || isTerminal(d), SHORT_LIMIT_MS);
    expect(detail.status, 'run B is PAUSED').toBe('paused');

    expectAccepted(await controlIngestion(request, run.tenant, run.ingestionId, 'resume'), 'step 13 resume');
    detail = await waitFor(request, run, (d) => d.status === 'running' || isTerminal(d), SHORT_LIMIT_MS);
    expect(detail.status, 'run B is RUNNING again').toBe('running');

    expectAccepted(await controlIngestion(request, run.tenant, run.ingestionId, 'pause'), 'step 13 second pause');
    detail = await waitFor(request, run, (d) => d.status === 'paused' || isTerminal(d), SHORT_LIMIT_MS);
    expect(detail.status, 'run B is PAUSED again').toBe('paused');

    expectAccepted(await controlIngestion(request, run.tenant, run.ingestionId, 'cancel'), 'step 13 cancel');
    detail = await waitFor(request, run, isTerminal, SHORT_LIMIT_MS);
    expect(detail.status, 'run B is CANCELLED').toBe('cancelled');
    state.processedAtCancelB = detail.counters.processed;
    save();
  });

  test('Step 14 Run B stays CANCELLED for 60 seconds; only the items processed before the pause exist', { tag: '@step-14' }, async ({ request }) => {
    test.skip(state.runs.b === undefined || state.processedAtCancelB === undefined, 'step 13 must cancel run B first');
    const run = state.runs.b!;
    await sleep(SHORT_LIMIT_MS);
    const detail = await getIngestion(request, run.tenant, run.ingestionId);
    expect(detail.status, 'run B stays CANCELLED').toBe('cancelled');
    expect(detail.counters.processed, 'the processed count does not increase').toBe(state.processedAtCancelB);
    const documents = await runDocuments(request, run);
    expect(documents.length, 'only the items processed before the cancel exist').toBeLessThanOrEqual(state.processedAtCancelB!);
  });

  test('Step 15 Run C: cancel while RUNNING with no pause; the state stays CANCELLED', { tag: '@step-15' }, async ({ request }) => {
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    const run = await startSharePointRun(request, { connectionId: CONNECTION_ID, scope: 'c', runId, rootPath: BULK_ROOT });
    state.runs.c = { ...run, status: 'queued' };
    save();

    // Cancel once the run is between 0 and 120 items, so the cancel hits a partly processed run.
    const partial = await waitFor(
      request,
      run,
      (d) => (d.counters.processed > 0 && d.counters.processed < BULK_COUNT) || isTerminal(d),
      SHORT_LIMIT_MS * 5
    );
    expect(isTerminal(partial), 'run C is still in progress when the cancel is sent').toBe(false);

    expectAccepted(await controlIngestion(request, run.tenant, run.ingestionId, 'cancel'), 'step 15 cancel');
    const detail = await waitFor(request, run, isTerminal, SHORT_LIMIT_MS);
    expect(detail.status, 'run C is CANCELLED').toBe('cancelled');

    await sleep(SHORT_LIMIT_MS);
    const later = await getIngestion(request, run.tenant, run.ingestionId);
    expect(later.status, 'run C stays CANCELLED').toBe('cancelled');
    expect(later.counters.processed, 'the processed count does not change after 60 seconds').toBe(detail.counters.processed);
    state.processedAtCancelC = later.counters.processed;
    save();
  });

  test('Step 16 Run C: fewer than 120 documents with no duplicates; the early item is found; pause, resume and cancel are rejected', { tag: '@step-16' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(state.runs.c === undefined || state.processedAtCancelC === undefined, 'step 15 must cancel run C first');
    const run = state.runs.c!;

    const documents = await runDocuments(request, run);
    expect(documents.length, 'fewer than 120 documents').toBeLessThan(BULK_COUNT);
    expect(new Set(documents.map((doc) => doc.document_id)).size, 'no duplicates').toBe(documents.length);

    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, run, EARLY_KEY, true);

    expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'pause'), 'step 16 pause');
    expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'resume'), 'step 16 resume');
    expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'cancel'), 'step 16 cancel');
    expect((await getIngestion(request, run.tenant, run.ingestionId)).status).toBe('cancelled');
  });

  test('Step 17 Rerun run C with the same connector and tenant: 120 documents; the items processed before the cancel are SKIPPED', { tag: '@step-17' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(state.runs.c === undefined || state.processedAtCancelC === undefined, 'step 15 must cancel run C first');
    test.setTimeout(RUN_LIMIT_MS + 60_000);

    // Same scope as run C, so it runs in the same project and connection.
    const run = await startSharePointRun(request, { connectionId: CONNECTION_ID, scope: 'c', runId, rootPath: BULK_ROOT });
    state.runs.cRerun = { ...run, status: 'queued' };
    save();

    const detail = await waitFor(request, run, isTerminal, RUN_LIMIT_MS);
    expect(detail.status, 'the rerun ends SUCCESS').toBe('succeeded');

    const documents = await runDocuments(request, run);
    expect(documents.length, `${BULK_COUNT} documents`).toBe(BULK_COUNT);
    expect(new Set(documents.map((doc) => doc.document_id)).size, 'no duplicates').toBe(BULK_COUNT);

    const skipped = await listAllIngestionDocuments(request, run.tenant, run.ingestionId, 'skipped');
    expect(skipped.length, 'the items processed before the cancel are SKIPPED').toBe(state.processedAtCancelC);

    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, run, LAST_KEY, true);
  });
});
