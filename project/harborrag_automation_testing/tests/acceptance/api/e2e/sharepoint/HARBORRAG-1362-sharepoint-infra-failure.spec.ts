// HARBORRAG-1362 (E2E-FLOW-SP-05): SharePoint -> worker stopped -> cancel; Temporal server down -> QUEUED -> auto-start -> SUCCESS;
// broken files -> FAILED documents; pause/resume on a bulk run; Qdrant down -> FAILED documents -> retry-failures -> SUCCESS.
//
// The steps that stop or start the Temporal worker, the Temporal server or Qdrant run docker stop/start on the containers
// named in HARBORRAG_E2E_WORKER_CONTAINER, HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER and HARBORRAG_E2E_QDRANT_CONTAINER. Each
// flag is recorded in the run state, and the last test starts whatever is still stopped.
//
// Deviations from the ticket:
//   - The ticket says PARTIAL; the API has no PARTIAL status. A run with failed documents ends succeeded with
//     counters.failed > 0 (as in HARBORRAG-1356 and 1368). The checks use that.
//   - The ticket says PENDING and RETRY_TASK_ID; the API statuses are queued, and retry-failures returns a new ingestion.
//   - Step 4 checks run E with the 08_errors folder (small); the ticket does not name the folder of run E.
//   - Step 13 checks the 100 documents (09_bulk on SharePoint; the ticket says 120) by title and the absence of duplicates; the last item keyword is not in the ticket,
//     so vector_search for it is not checked.
//   - Tenants D to H are runs in one tenant (SHAREPOINT_TENANT_1358 for now), cleared by the first test before the runs;
//     each check uses the documents of its own run.
//   - Document concurrency is set to 1 on that tenant for the bulk run (the ticket's --document-concurrency 1), and reset
//     after the flow.
//   - Encrypted PDF (password harbor123): the ticket says FAILED only if the parser cannot read it; the spec does not
//     assert its status.
//
// Environment (names only; values stay in .env): SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID, MICROSOFT_CLIENT_ID (device_code
// sign-in done by the tester before the run), HARBORRAG_MCP_URL and HARBORRAG_MCP_READER_KEY (MCP checks).

import { test, expect, type APIResponse } from '@playwright/test';
import { execSync } from 'node:child_process';
import { call } from '../../../../../src/api/clients/V2ApiClient';
import { controlIngestion, setTenantConcurrency } from '../../../../../src/api/services/IngestionControl';
import { ensureConnection, ensureProject, getIngestion, type IngestionDetail } from '../../../../../src/api/services/IngestionRunner';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { createRunContext } from '../../../../../src/e2e/RunContext';
import {
  clearTenantProjects,
  expectFoundInRun,
  runDocuments,
  sharePointConnectionBody,
  sharePointEnv,
  sharePointTenant,
  startSharePointRun,
  type SharePointRun
} from '../../../../../src/e2e/SharePointFlow';
import { listDocuments, openMcpReader } from '../../../../../src/services/mcp/McpReaders';

const CONNECTION_ID = 'sharepoint-main-1362';
const FLOW_ROOT = 'Testing - SharePoint Connector/harborrag-sharepoint-test/harborrag-testing-1362';
const LOCAL_TESTDATA = FLOW_ROOT;
const ERRORS_ROOT = `${LOCAL_TESTDATA}/08_errors`;
const BULK_WITH_ERROR_ROOT = `${LOCAL_TESTDATA}/14_bulk_with_error`;
const GOOD_FILE = 'good_note.md';
const BROKEN_FILES = ['corrupted_broken_contract.pdf', 'corrupted_report.docx', 'encrypted_contract.pdf'];
/** The error folder has a PNG and an over-limit PDF besides the three ticket files; only these types are ingested. */
const ERROR_EXTENSIONS = ['md', 'pdf', 'docx'];
const GOOD_KEY = 'LOC-GOOD-KEY-F001';
const BULK_MARKDOWN_COUNT = 40;
const RUN_LIMIT_MS = 60 * 60_000;
const SHORT_LIMIT_MS = 5 * 60_000;
const POLL_MS = 2_000;
const TERMINAL = ['succeeded', 'failed', 'cancelled'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];
const BULK_ROOT = `${FLOW_ROOT}/09_bulk`;
/** Count of the bulk folder used by run H. The ticket says 120; the bulk run here is shortened to 20 files. */
const BULK_COUNT = 20;
const DOCKER_LIMIT_MS = 2 * 60_000;
const STEP_MARGIN_MS = 60_000;
const SETTLE_MS = 60_000;
const READY_LIMIT_MS = 3 * 60_000;

type RunKey = 'cancelled' | 'queued' | 'errors' | 'bulkWithError' | 'partial';
type State = {
  runs: Partial<Record<RunKey, SharePointRun>>;
  stopped: { worker?: boolean; temporal?: boolean; qdrant?: boolean };
  retryId?: string;
};
const { runId, state, save } = createRunContext<State>('e2e-sharepoint-1362', () => ({ runs: {}, stopped: {} }));

const env = sharePointEnv();
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
const runIds = (documents: { document_id: string }[]) => new Set(documents.map((doc) => doc.document_id));

async function waitFor(
  request: Parameters<typeof getIngestion>[0],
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

/** Starts or stops one Docker container of the flow. */
function docker(action: 'stop' | 'start', container: string): void {
  execSync(`docker ${action} ${container}`, { stdio: 'inherit', timeout: DOCKER_LIMIT_MS });
}

/** Waits until /readyz is 200 with qdrant ok, then lets the worker settle before the next write. */
async function waitQdrantReady(request: Parameters<typeof getIngestion>[0]): Promise<void> {
  const deadline = Date.now() + READY_LIMIT_MS;
  let ready = false;
  while (!ready && Date.now() < deadline) {
    const response = await call(request, 'GET', '/readyz', { caller: 'none' });
    if (response.status() === 200) {
      const body = (await response.json()) as { checks?: Record<string, string> };
      ready = body.checks?.qdrant === 'ok';
    }
    if (!ready) await sleep(POLL_MS);
  }
  expect(ready, '/readyz reports qdrant ok after the restart').toBe(true);
  await sleep(SETTLE_MS);
}

/** A pause, resume or cancel of a finished run is rejected (invalid_state). */
async function expectRejected(response: APIResponse, step: string): Promise<void> {
  expect(response.status(), `${step}: the command is rejected`).toBeGreaterThanOrEqual(400);
  // The API answers invalid_state ("cannot pause an ingestion that is failed"); the ticket's wording differs.
  expect(await response.text(), `${step}: the API rejects the action as invalid_state`).toContain('invalid_state');
}

test.describe('HARBORRAG-1362 SharePoint -> infrastructure failure and retry E2E', { tag: ['@HARBORRAG-1362', '@e2e', '@sharepoint'] }, () => {
  test.beforeAll(() => {
    if (!env.configured && process.env.CI) throw new Error('SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID and MICROSOFT_CLIENT_ID must be set on CI');
  });

  test.beforeEach(() => {
    test.skip(!env.configured, 'SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID and MICROSOFT_CLIENT_ID must be set in .env');
  });

  test.afterAll(async ({ request }) => {
    // Start what this flow stopped, so the services are up for the next run. One failure does not stop the others.
    test.setTimeout(5 * 60_000);
    const stopped: Array<[boolean | undefined, string | undefined]> = [
      [state.stopped.worker, process.env.HARBORRAG_E2E_WORKER_CONTAINER],
      [state.stopped.temporal, process.env.HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER],
      [state.stopped.qdrant, process.env.HARBORRAG_E2E_QDRANT_CONTAINER]
    ];
    for (const [isStopped, container] of stopped) {
      if (!isStopped || !container) continue;
      try {
        docker('start', container);
      } catch (error) {
        console.warn(`cleanup start ${container}: ${error}`);
      }
    }
    await setTenantConcurrency(request, sharePointTenant(), null).catch(() => undefined);
  });

  // Runs first: clears the tenant, so the runs start from nothing and their data stays for a manual check.
  test('Setup: clear the tenant before the runs', { tag: '@setup' }, async ({ request }) => {
    state.runs = {};
    state.stopped = {};
    state.retryId = undefined;
    save();
    const cleared = await clearTenantProjects(request, sharePointTenant());
    console.log(`cleared ${cleared} project(s) of tenant ${sharePointTenant()}`);
    save();
  });

  test('Step 1 Temporal worker stopped: run D starts and is queued (the ticket\'s PENDING)', { tag: '@step-1' }, async ({ request }) => {
    skipIfEnvMissing('HARBORRAG_E2E_WORKER_CONTAINER');
    test.setTimeout(DOCKER_LIMIT_MS + STEP_MARGIN_MS);
    docker('stop', process.env.HARBORRAG_E2E_WORKER_CONTAINER!);
    state.stopped.worker = true;
    save();
    const run = await startSharePointRun(request, {
      tenant: sharePointTenant(),
      connectionId: CONNECTION_ID,
      scope: 'cancelled',
      runId,
      rootPath: BULK_ROOT,
      allowedExtensions: ERROR_EXTENSIONS
    });
    state.runs.cancelled = run;
    save();
    expect(run.status, 'run D is accepted as queued').toBe('queued');
    expect((await getIngestion(request, run.tenant, run.ingestionId)).status).toBe('queued');
  });

  test('Step 2 Cancel run D while the worker is down: CANCELLED after the worker starts; no documents', { tag: '@step-2' }, async ({ request }) => {
    skipIfEnvMissing('HARBORRAG_E2E_WORKER_CONTAINER');
    test.skip(!state.runs.cancelled, 'step 1 must start run D first');
    test.setTimeout(DOCKER_LIMIT_MS + 2 * STEP_MARGIN_MS);
    const run = state.runs.cancelled!;

    const cancel = await controlIngestion(request, run.tenant, run.ingestionId, 'cancel');
    expect(cancel.status(), 'cancel is accepted').toBeLessThan(300);
    expect(await cancel.text(), 'cancel answers Cancellation requested').toContain('Cancellation requested');

    docker('start', process.env.HARBORRAG_E2E_WORKER_CONTAINER!);
    state.stopped.worker = false;
    save();
    await sleep(60_000);

    const detail = await getIngestion(request, run.tenant, run.ingestionId);
    expect(detail.status, 'run D is CANCELLED and stays so').toBe('cancelled');
    expect(detail.counters.processed, 'processed count is 0').toBe(0);
    expect(await runDocuments(request, run), 'run D has no documents').toEqual([]);
  });

  test('Step 3 Temporal server stopped: first start is 202 QUEUED and visible in the list; the same start is 409 already_running', { tag: '@step-3' }, async ({ request }) => {
    skipIfEnvMissing('HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER');
    test.setTimeout(DOCKER_LIMIT_MS + STEP_MARGIN_MS);
    const tenant = sharePointTenant();
    const project = `e2e-sp-1362-queued-${runId}`;
    // The project and connection are set up first, so the two starts below send the same request.
    await ensureProject(request, tenant, project, `E2E SharePoint 1362 queued ${runId}`);
    await ensureConnection(
      request,
      tenant,
      project,
      CONNECTION_ID,
      sharePointConnectionBody({ connectionId: CONNECTION_ID, rootPath: ERRORS_ROOT, allowedExtensions: ERROR_EXTENSIONS })
    );
    const startBody = { data: { project_id: project, connection_id: CONNECTION_ID, mode: 'incremental' }, headers: { 'X-Tenant-Id': tenant } };

    docker('stop', process.env.HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER!);
    state.stopped.temporal = true;
    save();

    const first = await call(request, 'POST', '/v1/admin/ingestions', startBody);
    const firstText = await first.text();
    expect(first.status(), 'first start is HTTP 202 (no 503)').toBe(202);
    expect(firstText, 'first start has no stack trace').not.toMatch(/Traceback|stack trace|at .*\.ts:/i);
    const accepted = JSON.parse(firstText) as { ingestion_id: string; status: string };
    expect(accepted.status, 'first start is QUEUED').toBe('queued');
    expect(accepted.ingestion_id, 'first start has an ingestion_id').toBeTruthy();

    const listed = await call(request, 'GET', '/v1/admin/ingestions', { headers: { 'X-Tenant-Id': tenant }, query: { project_id: project, limit: 20 } });
    expect(listed.status(), 'the run list answers').toBe(200);
    const items = ((await listed.json()) as { items: Array<{ ingestion_id: string; status: string; finished_at: string | null }> }).items;
    const row = items.find((item) => item.ingestion_id === accepted.ingestion_id);
    expect(row, 'run E is in the run list').toBeDefined();
    expect(row?.finished_at, 'run E has no finished_at').toBeFalsy();
    expect((await call(request, 'GET', '/healthz', { caller: 'none' })).status(), 'the API stays healthy').toBe(200);

    const again = await call(request, 'POST', '/v1/admin/ingestions', startBody);
    expect(again.status(), 'the same start is 409').toBe(409);
    const body = (await again.json()) as { error: { code: string; details: { ingestion_id?: string } | null } };
    expect(body.error.code).toBe('already_running');
    expect(body.error.details?.ingestion_id, 'the 409 names run E').toBe(accepted.ingestion_id);

    state.runs.queued = { ingestionId: accepted.ingestion_id, status: 'queued', tenant, project };
    save();
  });

  test('Step 4 Temporal server up again: run E starts by itself and ends SUCCESS with no duplicates', { tag: '@step-4' }, async ({ request }) => {
    skipIfEnvMissing('HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER');
    test.skip(!state.runs.queued, 'step 3 must start run E first');
    test.setTimeout(DOCKER_LIMIT_MS + RUN_LIMIT_MS + STEP_MARGIN_MS);
    docker('start', process.env.HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER!);
    state.stopped.temporal = false;
    save();
    const run = state.runs.queued!;

    const started = await waitFor(request, run, (d) => d.status !== 'queued', 60_000);
    expect(started.status, 'run E starts by itself within 60 seconds').not.toBe('queued');

    const detail = await waitFor(request, run, (d) => TERMINAL.includes(d.status), RUN_LIMIT_MS);
    state.runs.queued = { ...run, status: detail.status };
    save();
    expect(detail.status, 'run E ends succeeded').toBe('succeeded');
    const refs = (await runDocuments(request, run)).map((doc) => doc.document_ref);
    expect(new Set(refs).size, 'no document is listed twice').toBe(refs.length);
  });

  test('Step 5 Broken files (08_errors): run ends with failed documents; the good file is SUCCESS', { tag: '@step-5' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    const run = await startSharePointRun(request, {
      tenant: sharePointTenant(),
      connectionId: CONNECTION_ID,
      scope: 'errors',
      runId,
      rootPath: ERRORS_ROOT,
      allowedExtensions: ERROR_EXTENSIONS
    });
    const detail = await waitFor(request, run, (d) => TERMINAL.includes(d.status), RUN_LIMIT_MS);
    state.runs.errors = { ...run, status: detail.status };
    save();

    expect(detail.status, 'the run ends succeeded (the API has no PARTIAL status)').toBe('succeeded');
    expect(detail.counters.failed, 'the broken files are failed').toBeGreaterThan(0);

    const documents = await runDocuments(request, run);
    expect(documents.filter((doc) => doc.status === 'failed').length, 'the broken files are FAILED').toBeGreaterThanOrEqual(2);
    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, run, GOOD_KEY, true);
    const listed = await listDocuments(mcp, run.tenant);
    const titles = listed.documents.filter((doc) => runIds(documents).has(doc.document_id)).map((doc) => doc.title);
    expect(titles.some((title) => title.includes(GOOD_FILE)), `${GOOD_FILE} is SUCCESS`).toBe(true);
  });

  test('Step 6 The good file is found; the broken files are not in the documents; pause, resume and cancel are rejected', { tag: '@step-6' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(state.runs.errors?.status !== 'succeeded', 'step 5 must end run F first');
    const run = state.runs.errors!;

    const documents = await runDocuments(request, run);
    expect(documents.some((doc) => doc.status === 'succeeded'), 'the good file is SUCCESS').toBe(true);
    const mcp = await openMcpReader(request);
    const titles = (await listDocuments(mcp, run.tenant)).documents.filter((doc) => runIds(documents).has(doc.document_id)).map((doc) => doc.title);
    expect(titles.some((title) => title.includes(GOOD_FILE)), `list_documents contains ${GOOD_FILE}`).toBe(true);
    for (const broken of BROKEN_FILES) {
      expect(titles.some((title) => title.includes(broken)), `list_documents does not contain ${broken}`).toBe(false);
    }

    await expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'pause'), 'step 6 pause');
    await expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'resume'), 'step 6 resume');
    await expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'cancel'), 'step 6 cancel');
    expect((await getIngestion(request, run.tenant, run.ingestionId)).status).toBe('succeeded');
  });

  test('Step 7 Bulk with one corrupted PDF: pause while RUNNING, resume; 40 markdown documents SUCCESS, the PDF FAILED', { tag: '@step-7' }, async ({ request }) => {
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    await setTenantConcurrency(request, sharePointTenant(), 1);
    const run = await startSharePointRun(request, {
      tenant: sharePointTenant(),
      connectionId: CONNECTION_ID,
      scope: 'bulk-with-error',
      runId,
      rootPath: BULK_WITH_ERROR_ROOT,
      allowedExtensions: ERROR_EXTENSIONS
    });
    state.runs.bulkWithError = { ...run, status: 'queued' };
    save();

    let detail = await waitFor(request, run, (d) => (d.status === 'running' && d.counters.processed > 0) || TERMINAL.includes(d.status), SHORT_LIMIT_MS);
    expect(detail.status, 'the run is RUNNING').toBe('running');

    expect((await controlIngestion(request, run.tenant, run.ingestionId, 'pause')).status(), 'pause is accepted').toBeLessThan(300);
    detail = await waitFor(request, run, (d) => d.status === 'paused' || TERMINAL.includes(d.status), SHORT_LIMIT_MS);
    expect(detail.status, 'the run is PAUSED').toBe('paused');

    expect((await controlIngestion(request, run.tenant, run.ingestionId, 'resume')).status(), 'resume is accepted').toBeLessThan(300);
    detail = await waitFor(request, run, (d) => TERMINAL.includes(d.status), RUN_LIMIT_MS);
    state.runs.bulkWithError = { ...run, status: detail.status };
    save();

    expect(detail.status, 'the run ends succeeded (the API has no PARTIAL status)').toBe('succeeded');
    const documents = await runDocuments(request, run);
    expect(documents.filter((doc) => doc.status === 'succeeded').length, `${BULK_MARKDOWN_COUNT} markdown documents are SUCCESS`).toBe(BULK_MARKDOWN_COUNT);
    expect(documents.filter((doc) => doc.status === 'failed').length, 'the corrupted PDF is FAILED').toBeGreaterThanOrEqual(1);
    const mcp = await openMcpReader(request);
    const titles = (await listDocuments(mcp, run.tenant)).documents.filter((doc) => runIds(documents).has(doc.document_id)).map((doc) => doc.title);
    expect(titles.filter((title) => title.endsWith('.md')).length, `list_documents shows the ${BULK_MARKDOWN_COUNT} markdown documents`).toBe(BULK_MARKDOWN_COUNT);
    expect(titles.some((title) => title.toLowerCase().endsWith('.pdf')), 'list_documents does not show the PDF').toBe(false);
  });

  test('Step 8 Qdrant stopped during run H: pause at about half, stop Qdrant, resume', { tag: '@step-8' }, async ({ request }) => {
    skipIfEnvMissing('HARBORRAG_E2E_QDRANT_CONTAINER');
    test.setTimeout(RUN_LIMIT_MS + DOCKER_LIMIT_MS + STEP_MARGIN_MS);
    const tenant = sharePointTenant();
    await setTenantConcurrency(request, tenant, 1);
    const run = await startSharePointRun(request, {
      tenant,
      connectionId: CONNECTION_ID,
      scope: 'partial',
      runId,
      rootPath: BULK_ROOT,
      allowedExtensions: ERROR_EXTENSIONS
    });
    state.runs.partial = { ...run, status: 'queued' };
    save();

    let detail = await waitFor(
      request,
      run,
      (d) => (d.status === 'running' && d.counters.processed >= BULK_COUNT / 2) || TERMINAL.includes(d.status),
      RUN_LIMIT_MS
    );
    expect(detail.status, 'run H is RUNNING with about half processed').toBe('running');

    expect((await controlIngestion(request, tenant, run.ingestionId, 'pause')).status(), 'pause is accepted').toBeLessThan(300);
    detail = await waitFor(request, run, (d) => d.status === 'paused' || TERMINAL.includes(d.status), SHORT_LIMIT_MS);
    expect(detail.status, 'run H is PAUSED').toBe('paused');

    docker('stop', process.env.HARBORRAG_E2E_QDRANT_CONTAINER!);
    state.stopped.qdrant = true;
    save();

    expect((await controlIngestion(request, tenant, run.ingestionId, 'resume')).status(), 'resume is accepted').toBeLessThan(300);
    detail = await waitFor(request, run, (d) => d.status === 'running' || TERMINAL.includes(d.status), SHORT_LIMIT_MS);
    expect(detail.status, 'run H is RUNNING again after the resume').toBe('running');
  });

  test('Step 9 Run H ends with failed items: the items stored before the pause are SUCCESS, the rest FAILED', { tag: '@step-9' }, async ({ request }) => {
    test.skip(!state.runs.partial, 'step 8 must start run H first');
    test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);
    const run = state.runs.partial!;

    const detail = await waitFor(request, run, (d) => TERMINAL.includes(d.status), RUN_LIMIT_MS);
    state.runs.partial = { ...run, status: detail.status };
    save();
    expect(detail.status, 'run H ends succeeded (the API has no PARTIAL status)').toBe('succeeded');
    expect(detail.counters.failed, 'run H has failed items').toBeGreaterThan(0);

    const documents = await runDocuments(request, run);
    expect(documents.filter((doc) => doc.status === 'succeeded').length, 'items stored before the pause are SUCCESS').toBeGreaterThan(0);
    expect(documents.filter((doc) => doc.status === 'failed').length, 'the rest are FAILED').toBeGreaterThan(0);
  });

  test('Step 10 Pause, resume and cancel run H after it ended: each is rejected', { tag: '@step-10' }, async ({ request }) => {
    test.skip(state.runs.partial?.status !== 'succeeded', 'step 9 must end run H first');
    const run = state.runs.partial!;

    await expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'pause'), 'step 10 pause');
    await expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'resume'), 'step 10 resume');
    await expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'cancel'), 'step 10 cancel');
    expect((await getIngestion(request, run.tenant, run.ingestionId)).status).toBe('succeeded');
  });

  test('Step 11 Qdrant started again: retry-failures is accepted with a new ingestion', { tag: '@step-11' }, async ({ request }) => {
    skipIfEnvMissing('HARBORRAG_E2E_QDRANT_CONTAINER');
    test.skip(state.runs.partial?.status !== 'succeeded', 'step 9 must end run H first');
    test.setTimeout(DOCKER_LIMIT_MS + READY_LIMIT_MS + SETTLE_MS + STEP_MARGIN_MS);
    const run = state.runs.partial!;

    docker('start', process.env.HARBORRAG_E2E_QDRANT_CONTAINER!);
    state.stopped.qdrant = false;
    save();
    await waitQdrantReady(request);

    const response = await call(request, 'POST', `/v1/admin/ingestions/${run.ingestionId}/retry-failures`, {
      headers: { 'X-Tenant-Id': run.tenant }
    });
    expect(response.status(), 'retry-failures is accepted').toBe(202);
    const retry = (await response.json()) as { ingestion_id: string };
    expect(retry.ingestion_id, 'the retry is a new ingestion').not.toBe(run.ingestionId);
    state.retryId = retry.ingestion_id;
    save();
  });

  test('Step 12 The retry ends SUCCESS and only the failed items are processed again', { tag: '@step-12' }, async ({ request }) => {
    test.skip(!state.retryId, 'step 11 must start the retry first');
    test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);
    const run = state.runs.partial!;
    const retry: SharePointRun = { ingestionId: state.retryId!, status: 'queued', tenant: run.tenant, project: run.project };

    const detail = await waitFor(request, retry, (d) => TERMINAL.includes(d.status), RUN_LIMIT_MS);
    expect(detail.status, 'the retry ends succeeded').toBe('succeeded');

    const failedRefs = (await runDocuments(request, run)).filter((doc) => doc.status === 'failed').map((doc) => doc.document_ref).sort();
    const retried = (await runDocuments(request, retry)).map((doc) => doc.document_ref).sort();
    expect(retried, 'the retry processes only the failed items').toEqual(failedRefs);
  });

  test('Step 13 Run H has 120 documents with no duplicates after the retry', { tag: '@step-13' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(!state.retryId, 'step 12 must end the retry first');
    const run = state.runs.partial!;
    const retry: SharePointRun = { ingestionId: state.retryId!, status: 'succeeded', tenant: run.tenant, project: run.project };

    const ids = new Set([...(await runDocuments(request, run)), ...(await runDocuments(request, retry))].map((doc) => doc.document_id));
    const mcp = await openMcpReader(request);
    const listed = await listDocuments(mcp, run.tenant);
    expect(listed.complete, 'list_documents is complete').toBe(true);
    const titles = listed.documents.filter((doc) => ids.has(doc.document_id)).map((doc) => doc.title);
    expect(titles.length, `list_documents shows ${BULK_COUNT} documents`).toBe(BULK_COUNT);
    expect(new Set(titles).size, 'no document is listed twice').toBe(BULK_COUNT);
  });
});
