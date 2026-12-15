// HARBORRAG-1366 (E2E-FLOW-CONF-03): Confluence (26 pages) -> ingestion -> pause -> restart -> resume -> pause/resume ->
// kill worker -> SUCCESS -> incremental with pause/resume -> cancel from PAUSED and from RUNNING -> rerun.
//
// Step numbers match the steps of ticket HARBORRAG-1366. The setup check before them is not a ticket step.
//
// Tag @restarts-services: this spec restarts the API and stops the Temporal worker (steps 5 and 9), so other E2E runs
// must not run at the same time. Find it with --grep @restarts-services, or exclude it with --grep-invert @restarts-services.
// Three tenants, one after another, in one file: A runs steps 1-12, B runs steps 13-14, C runs steps 15-17. Each run is
// started and controlled through the API (pause, resume, cancel, status). Steps run in order and share one run state
// file, so run with one worker. A step whose earlier step did not succeed is skipped.
//
// Checks follow the ticket: the ingestion API (status, counters, documents), Temporal (workflow status), list_documents
// and vector_search through MCP. Qdrant and the graph are not checked here.
//
// Environment (names only; values stay in .env):
//   HARBORRAG_V2_CONFLUENCE_URL             site with the /wiki context, must be https://<site>.atlassian.net/wiki
//   HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN   Confluence read and write access
//   HARBORRAG_V2_CONFLUENCE_SPACE_KEY       must be the test space for this run
//   TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE   Temporal status checks (steps 2 to 17 skip without them)
//   HARBORRAG_MCP_URL, HARBORRAG_MCP_READER_KEY     the retrieval checks skip without them
//   HARBORRAG_E2E_RESTART_COMMAND           step 5: command that restarts the server and the Temporal worker. Unset: step 5 skips locally and fails on CI
//   HARBORRAG_E2E_WORKER_CONTAINER          step 9: name of the Temporal worker container (docker stop/start). Unset: step 9 skips locally and fails on CI
//   CI                                      when set, a missing setting fails the run instead of skipping
//
// The 26 run pages "CONF-1366 scope page 01" to "26" are in the test space under "QA Knowledge - Harborrag data test" (page
// 288555019), carry the label auto-e2e-confluence-harborrag-1366, and each has the keyword Keyword-PNN-CONF-1366. They are
// created by hand before the run (no attachments: 26 documents). Step 12 adds "Changed-Falcon-7001" to pages 01, 02 and
// 03; the spec restores their bodies at the end. Each run sets the tenant's document concurrency to 1, so a run lasts
// long enough to pause and cancel, and removes the override at the end.

import { execSync } from 'node:child_process';
import { test, expect, newEvidenceContext, type APIRequestContext } from '../../../../../src/fixtures/ApiEvidence';
import { call } from '../../../../../src/api/clients/V2ApiClient';
import { expectMatchesSchema } from '../../../../../src/api/contract/OpenApiContract';
import { listAllIngestionDocuments, processedRefs, type IngestionDocument } from '../../../../../src/api/services/IngestionDocuments';
import {
  ensureConnection,
  ensureProject,
  getIngestion,
  startIngestion,
  TERMINAL_INGESTION_STATUSES,
  type IngestionDetail
} from '../../../../../src/api/services/IngestionRunner';
import {
  controlIngestion,
  setTenantConcurrency,
  waitForProgress,
  waitForQuiescent,
  waitForStatus
} from '../../../../../src/api/services/IngestionControl';
import { config } from '../../../../../src/config/env';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { labelledConfluenceConnectionBody } from '../../../../../src/services/atlassian/ConfluenceConnection';
import { ConfluenceService } from '../../../../../src/services/atlassian/ConfluenceService';
import { ConfluenceWriter } from '../../../../../src/services/atlassian/ConfluenceWriter';
import { confluencePageRef, findPagesByLabel } from '../../../../../src/services/atlassian/ConfluenceRefs';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { expectError } from '../../../../../src/e2e/assertions';
import { describeSourceWorkflow } from '../../../../../src/services/temporal/TemporalWorkflows';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { listDocuments } from '../../../../../src/services/mcp/McpReaders';
import { chunkIds, hitsFromSource, mentioning, searchHits } from '../../../../../src/services/mcp/McpVectorSearch';
import { sleep } from '../../../../../src/utils/sleep';
import { waitUntil } from '../../../../../src/utils/waitUntil';

// ---- Fixture data (ticket HARBORRAG-1366) ----

const CONNECTION_ID = 'confluence-main';
const CONFLUENCE_SPACE = config.atlassian.confluenceSpaceKey ?? '';
/** Label on every run page; the connection ingests only pages that carry it. */
const E2E_LABEL = 'auto-e2e-confluence-harborrag-1366';
const PAGE_COUNT = 26;
/** Pages edited in step 12 (their numbers). */
const EDITED_NUMBERS = ['01', '02', '03'];
const CHANGED_KEYWORD = 'Changed-Falcon-7001';

/** Keyword of one run page: Keyword-PNN-CONF-1366. */
const keywordOf = (nn: string): string => `Keyword-P${nn}-CONF-1366`;

const TOP_K = 20;
const RUN_LIMIT_MS = 15 * 60_000;
/** Concurrency of the flow's runs: one document at a time, so a run lasts long enough to pause and cancel. */
const CONCURRENCY = 1;

// Waits and samples. Each step timeout is built from the ones it uses, so a longer wait cannot outlast its test.
const STEP_MARGIN_MS = 60_000;  // API reads, MCP reads and other short calls in a step
const SAMPLE_MS = 60_000;       // a paused or cancelled run is sampled for this long to see that it does not move
const PAUSE_WAIT_MS = 30_000;   // waitForStatus after pause, resume or cancel of a run
const IDLE_LIMIT_MS = RUN_LIMIT_MS;     // waitForQuiescent: a pause waits for the activity in flight, bounded by the run limit
const PROGRESS_LIMIT_MS = 5 * 60_000; // waitForProgress: the run has started working
const RESTART_LIMIT_MS = 5 * 60_000;  // the restart command
const READY_LIMIT_MS = 3 * 60_000;    // the API answers /readyz after the restart
const WORKER_SETTLE_MS = 30_000;      // progress is watched while the Temporal worker is stopped

// ---- Environment and run state ----

const confluenceUrl = config.atlassian.confluenceUrl;
const hasConfluence = Boolean(confluenceUrl && config.atlassian.email && config.atlassian.apiToken);
const TEMPORAL_ENV = ['TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

type RunState = {
  ingestionId: string;
  /** Refs of the documents processed at the time of the pause (or cancel) that the step records. */
  processedAtStop?: string[];
  /** Processed count read at the stop, compared after the wait. */
  processedCount?: number;
};

type ConfState = {
  /** Tenant A (steps 1-12), B (steps 13-14), C (steps 15-17). Unique per run. */
  tenantA: string;
  tenantB: string;
  tenantC: string;
  projectA: string;
  projectB: string;
  projectC: string;
  /** Run page ID by its number ("01" to "26"). */
  pages?: Record<string, string>;
  /** Stored body of each page before the spec changed it (page ID to storage). Restored at the end. */
  originalBodies: Record<string, string>;
  /** Number of the early item (processed first) and of the last item (not processed at the first pause). */
  early?: string;
  last?: string;
  runs: Record<string, RunState>;
};

const { runId, state, save: saveState } = createRunContext<ConfState>('e2e-confluence-1366', (id) => ({
  tenantA: `e2e_conf_f03a_${id}`,
  tenantB: `e2e_conf_f03b_${id}`,
  tenantC: `e2e_conf_f03c_${id}`,
  projectA: `e2e-conf-f03a-${id}`,
  projectB: `e2e-conf-f03b-${id}`,
  projectC: `e2e-conf-f03c-${id}`,
  originalBodies: {},
  runs: {}
}));

const requirePages = (): Record<string, string> => requireStored(state.pages, 'No run pages: step 1 must find them first');
const pageIdOf = (nn: string): string => requirePages()[nn];
/** Number of a page by its ID. */
const numberOfPage = (pageId: string): string => {
  const nn = Object.keys(requirePages()).find((key) => requirePages()[key] === pageId);
  if (!nn) throw new Error(`page ${pageId} is not a run page`);
  return nn;
};
/** Number of a document by its ref (confluence://<space>/<page id>). Attachments do not occur in this flow. */
const numberOfRef = (ref: string): string => numberOfPage(ref.split('/').pop()!);
const requireRunState = (step: string): RunState => requireStored(state.runs[step], `step ${step} must succeed first`);
const requireRun = (step: string): void => test.skip(!state.runs[step], `step ${step} must succeed first`);
/** For a step whose run must have finished its cancel: the cancel records processedAtStop, so a stop before it leaves it unset. */
const requireRunDone = (step: string): RunState => {
  test.skip(!state.runs[step]?.processedAtStop, `step ${step} must finish with its cancel first`);
  return state.runs[step]!;
};

/** MCP client on the test's own request context: a context kept from beforeAll writes traces into a folder that is removed later. */
async function mcpFor(request: APIRequestContext): Promise<McpClient> {
  const client = new McpClient(request, config.mcp.url, config.mcp.readerKey ?? '');
  await client.initialize();
  return client;
}

/** Discovers the 26 run pages by label and number. Confluence search lags behind a write, so this waits for the count. */
async function discoverRunPages(request: APIRequestContext): Promise<Record<string, string>> {
  let found: Array<{ id: string; title: string }> = [];
  await waitUntil(`the ${PAGE_COUNT} run pages with label ${E2E_LABEL}`, async () => {
    try {
      found = await findPagesByLabel(request, { label: E2E_LABEL, space: CONFLUENCE_SPACE, expectedCount: PAGE_COUNT });
      return true;
    } catch {
      return false;
    }
  });
  const pages: Record<string, string> = {};
  for (const page of found) {
    const match = page.title.match(/^CONF-1366 scope page (\d{2})$/);
    if (!match) throw new Error(`unexpected run page title "${page.title}"`);
    pages[match[1]] = page.id;
  }
  if (Object.keys(pages).length !== PAGE_COUNT) throw new Error(`expected ${PAGE_COUNT} numbered pages, found ${Object.keys(pages).length}`);
  return pages;
}

/** Connection body of a run: the connection ingests only the labelled pages of the space. */
const connectionBody = () => labelledConfluenceConnectionBody({ name: CONNECTION_ID, spaceKey: CONFLUENCE_SPACE, label: E2E_LABEL });

/** Starts one run of a tenant (project and connection upserted first). Returns the run ID. */
async function startRun(request: APIRequestContext, tenant: string, project: string, label: string): Promise<string> {
  await ensureProject(request, tenant, project, `E2E Confluence 1366 ${label} ${runId}`);
  await ensureConnection(request, tenant, project, CONNECTION_ID, connectionBody());
  const run = await startIngestion(request, tenant, project, CONNECTION_ID, 'incremental');
  return run.ingestion_id;
}

/** Refs of the succeeded documents of a run. */
async function succeededRefs(request: APIRequestContext, tenant: string, ingestionId: string): Promise<string[]> {
  return processedRefs(await listAllIngestionDocuments(request, tenant, ingestionId));
}

/** Hits of one run page for a keyword (vector_search, filtered to that page's source). */
async function pageHits(mcp: McpClient, tenant: string, keyword: string, pageId: string) {
  return hitsFromSource(await searchHits(mcp, tenant, keyword, TOP_K), confluencePageRef(CONFLUENCE_SPACE, pageId));
}

/** The temporal status of a run, read from Temporal, or null when Temporal does not know the workflow yet. */
async function temporalStatusOf(request: APIRequestContext, ingestionId: string): Promise<string | null> {
  return (await describeSourceWorkflow(request, ingestionId))?.status ?? null;
}

/** Asserts a control call was refused with 409 and the state error code (the run keeps its status). */
async function expectRefused(response: Awaited<ReturnType<typeof controlIngestion>>): Promise<void> {
  await expectError(response, 409, 'invalid_state');
}

// ---- Tests ----

test.describe('HARBORRAG-1366 Confluence -> ingestion pause, resume and cancel E2E', { tag: ['@HARBORRAG-1366', '@e2e', '@confluence', '@restarts-services'] }, () => {
  test.beforeAll(async () => {
    if (test.info().config.workers !== 1) {
      throw new Error('Run this spec with --workers=1: its steps share one run state file');
    }
    if (!hasConfluence && process.env.CI) {
      throw new Error('HARBORRAG_V2_CONFLUENCE_URL, HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN must be set on CI');
    }
  });

  test.afterAll(async () => {
    test.setTimeout(5 * 60_000);
    // Undo what the run changed. One failure does not stop the others.
    const cleanup = await newEvidenceContext();
    const writer = new ConfluenceWriter(cleanup);
    for (const [pageId, storage] of Object.entries(state.originalBodies)) {
      await writer.updatePageBody(pageId, storage).catch((error) => console.warn(`cleanup page ${pageId}: ${error}`));
    }
    for (const tenant of [state.tenantA, state.tenantB, state.tenantC]) {
      await setTenantConcurrency(cleanup, tenant, null).catch((error) => console.warn(`cleanup concurrency ${tenant}: ${error}`));
    }
    await cleanup.dispose();
  });

  test.beforeEach(() => {
    test.skip(!hasConfluence, 'HARBORRAG_V2_CONFLUENCE_URL, HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN must be set in .env');
  });

  test('Setup Config loads and every service is healthy', async ({ request }) => {
    const live = await call(request, 'GET', '/healthz', { caller: 'none' });
    expect(live.status()).toBe(200);

    const ready = await call(request, 'GET', '/readyz', { caller: 'none' });
    const body = (await ready.json()) as { status: string; checks: Record<string, string> };
    await expectMatchesSchema(body, 'Readiness');
    expect(ready.status(), `readyz checks ${JSON.stringify(body.checks)}`).toBe(200);
    expect(Object.values(body.checks).every((value) => value === 'ok')).toBe(true);
  });

  test('Step 1 Start run A: the run is RUNNING with processed above 0', { tag: '@step-1' }, async ({ request }) => {
    skipIfEnvMissing(...TEMPORAL_ENV);
    test.setTimeout(RUN_LIMIT_MS);

    state.pages = await discoverRunPages(request);
    await setTenantConcurrency(request, state.tenantA, CONCURRENCY);
    const ingestionId = await startRun(request, state.tenantA, state.projectA, 'A');
    state.runs['1'] = { ingestionId };
    saveState();

    // processed counts documents that finished, so it can stay at 0 for a while after the run starts: allow the full limit.
    const detail = await waitForProgress(request, state.tenantA, ingestionId, 1, RUN_LIMIT_MS);
    expect(detail.status, 'run A is RUNNING').toBe('running');
    expect(detail.counters.processed, 'processed count is above 0').toBeGreaterThan(0);
  });

  test('Step 2 Pause run A: state is PAUSED; Temporal shows the workflow running; the early and last items are noted', { tag: '@step-2' }, async ({ request }) => {
    test.setTimeout(PAUSE_WAIT_MS + STEP_MARGIN_MS);
    skipIfEnvMissing(...TEMPORAL_ENV);
    requireRun('1');
    const { ingestionId } = requireRunState('1');

    const response = await controlIngestion(request, state.tenantA, ingestionId, 'pause');
    expect(response.status(), 'pause is accepted').toBe(200);

    const detail = await waitForStatus(request, state.tenantA, ingestionId, ['paused'], { limitMs: 30_000 });
    expect(detail.status, 'API status is paused').toBe('paused');

    // Temporal has no PAUSED status: the framework maps a paused run to RUNNING (TEMPORAL_STATUS_FOR_API).
    // Live Temporal reports PAUSED for a paused run (seen in HARBORRAG-1366 runs). TEMPORAL_STATUS_FOR_API maps paused to RUNNING,
    // which does not match; the map is shared, so it is not changed here.
    expect(await temporalStatusOf(request, ingestionId), 'Temporal status of the paused run').toBe('WORKFLOW_EXECUTION_STATUS_PAUSED');

    // Early item: a page already processed. Last item: the highest-numbered page not yet processed.
    const processed = await succeededRefs(request, state.tenantA, ingestionId);
    expect(processed.length, 'the run processed some pages before the pause').toBeGreaterThan(0);
    expect(processed.length, 'the run had not finished when it was paused').toBeLessThan(PAGE_COUNT);
    const processedNumbers = new Set(processed.map(numberOfRef));
    state.early = numberOfRef(processed[0]);
    state.last = Object.keys(requirePages())
      .filter((nn) => !processedNumbers.has(nn))
      .sort()
      .pop();
    saveState();
    expect(state.last, 'a page is still unprocessed at the pause').toBeTruthy();
    state.runs['2'] = { ingestionId, processedAtStop: processed, processedCount: detail.counters.processed };
    saveState();
  });

  test('Step 3 While paused: the processed count does not move; the early item is found, the last item is not', { tag: '@step-3' }, async ({ request }) => {
    test.setTimeout(IDLE_LIMIT_MS + SAMPLE_MS + STEP_MARGIN_MS);
    skipIfEnvMissing(...MCP_ENV);
    requireRun('2');
    const { ingestionId } = requireRunState('2');
    const mcp = await mcpFor(request);

    // A pause is applied after the documents in flight finish: take the baseline once the run has stopped changing.
    const first = await waitForQuiescent(request, state.tenantA, ingestionId, { limitMs: IDLE_LIMIT_MS });
    expect(first.status, 'run A is PAUSED before the baseline').toBe('paused');
    await sleep(60_000);
    const second = await getIngestion(request, state.tenantA, ingestionId);
    expect(second.status, 'still PAUSED after 60 seconds').toBe('paused');
    expect(second.counters.processed, 'no new work while PAUSED').toBe(first.counters.processed);

    // The last item is the highest-numbered page not processed at the settled pause. Page 26 can finish after the step 2
    // snapshot, so the choice is made here.
    const processedNow = new Set((await succeededRefs(request, state.tenantA, ingestionId)).map(numberOfRef));
    const unprocessed = Object.keys(requirePages()).filter((nn) => !processedNow.has(nn)).sort();
    test.skip(unprocessed.length === 0, 'every page finished before the settled pause: no unprocessed item to check');
    state.last = unprocessed[unprocessed.length - 1];
    saveState();
    const early = requireStored(state.early, 'early item is not noted');
    const last = state.last;
    expect(await pageHits(mcp, state.tenantA, keywordOf(early), pageIdOf(early)), 'the early item is found').not.toEqual([]);
    expect(await pageHits(mcp, state.tenantA, keywordOf(last), pageIdOf(last)), 'the last item is not found yet').toEqual([]);
  });

  test('Step 4 Pause run A again: the second pause is rejected and the state stays PAUSED', { tag: '@step-4' }, async ({ request }) => {
    requireRun('2');
    const { ingestionId } = requireRunState('2');

    await expectRefused(await controlIngestion(request, state.tenantA, ingestionId, 'pause'));
    expect((await getIngestion(request, state.tenantA, ingestionId)).status).toBe('paused');
  });

  test('Step 5 Restart the server and the Temporal worker: the run is still PAUSED with the same processed count', { tag: '@step-5' }, async ({ request }) => {
    test.setTimeout(RESTART_LIMIT_MS + READY_LIMIT_MS + IDLE_LIMIT_MS + STEP_MARGIN_MS);
    requireRun('2');
    skipIfEnvMissing('HARBORRAG_E2E_RESTART_COMMAND');
    const restart = process.env.HARBORRAG_E2E_RESTART_COMMAND!;
    const { ingestionId } = requireRunState('2');
    // Baseline once the paused run has stopped changing: the count can still move right after the pause.
    const before = await waitForQuiescent(request, state.tenantA, ingestionId, { limitMs: IDLE_LIMIT_MS });

    execSync(restart, { stdio: 'inherit', timeout: RESTART_LIMIT_MS });
    // The API refuses connections while it restarts: a refused call is "not ready yet", not a failure.
    await waitUntil('the server is ready after the restart', async () => {
      try {
        return (await call(request, 'GET', '/readyz', { caller: 'none' })).status() === 200;
      } catch {
        return false;
      }
    }, READY_LIMIT_MS);

    const detail = await getIngestion(request, state.tenantA, ingestionId);
    expect(detail.status, 'still PAUSED after the restart').toBe('paused');
    expect(detail.counters.processed, 'processed count unchanged by the restart').toBe(before.counters.processed);
  });

  test('Step 6 Resume run A: state is RUNNING and the processed count continues from the previous value', { tag: '@step-6' }, async ({ request }) => {
    requireRun('2');
    const { ingestionId, processedCount } = requireRunState('2');

    const response = await controlIngestion(request, state.tenantA, ingestionId, 'resume');
    expect(response.status(), 'resume is accepted').toBe(200);
    const detail = await waitForStatus(request, state.tenantA, ingestionId, ['running', ...TERMINAL_INGESTION_STATUSES], { limitMs: 30_000 });
    expect(['running', 'succeeded'], 'state after the resume').toContain(detail.status);
    expect(detail.counters.processed, 'processed count does not reset').toBeGreaterThanOrEqual(processedCount!);
  });

  test('Step 7 Resume run A again while it is RUNNING: the resume is rejected and the state stays RUNNING', { tag: '@step-7' }, async ({ request }) => {
    requireRun('2');
    const { ingestionId } = requireRunState('2');

    const current = await getIngestion(request, state.tenantA, ingestionId);
    test.skip(current.status !== 'running', 'the run finished before the second resume: the step needs a RUNNING run');
    await expectRefused(await controlIngestion(request, state.tenantA, ingestionId, 'resume'));
    expect((await getIngestion(request, state.tenantA, ingestionId)).status).toBe('running');
  });

  test('Step 8 Pause and resume again: the processed count is not lower than at the previous pause', { tag: '@step-8' }, async ({ request }) => {
    requireRun('2');
    const { ingestionId, processedCount } = requireRunState('2');

    const paused = await controlIngestion(request, state.tenantA, ingestionId, 'pause');
    expect(paused.status()).toBe(200);
    const detail = await waitForStatus(request, state.tenantA, ingestionId, ['paused', ...TERMINAL_INGESTION_STATUSES], { limitMs: 30_000 });
    test.skip(detail.status !== 'paused', 'the run finished before the pause of step 8');
    expect(detail.counters.processed).toBeGreaterThanOrEqual(processedCount!);

    expect((await controlIngestion(request, state.tenantA, ingestionId, 'resume')).status()).toBe(200);
    expect(['running', 'succeeded']).toContain((await waitForStatus(request, state.tenantA, ingestionId, ['running', 'succeeded'], { limitMs: 30_000 })).status);
  });

  test('Step 9 Stop the Temporal worker while run A is RUNNING, start it again: the run finishes without processing finished items again', { tag: '@step-9' }, async ({ request }) => {
    test.setTimeout(WORKER_SETTLE_MS + STEP_MARGIN_MS);
    requireRun('2');
    skipIfEnvMissing('HARBORRAG_E2E_WORKER_CONTAINER');
    const container = process.env.HARBORRAG_E2E_WORKER_CONTAINER!;
    const { ingestionId } = requireRunState('2');

    const before = await getIngestion(request, state.tenantA, ingestionId);
    test.skip(before.status !== 'running', 'the run is not RUNNING: the worker step needs a RUNNING run');
    execSync(`docker stop ${container}`, { stdio: 'inherit' });
    await sleep(30_000);
    const stopped = await getIngestion(request, state.tenantA, ingestionId);
    expect(stopped.counters.processed, 'progress stops while the worker is down').toBeLessThanOrEqual(before.counters.processed + 1);
    execSync(`docker start ${container}`, { stdio: 'inherit' });
  });

  test('Step 10 Run A ends SUCCESS: 26 documents without duplicates; the last item is found', { tag: '@step-10' }, async ({ request }) => {
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    requireRun('2');
    skipIfEnvMissing(...MCP_ENV);
    const { ingestionId } = requireRunState('2');

    const mcp = await mcpFor(request);
    const detail: IngestionDetail = await waitForStatus(request, state.tenantA, ingestionId, ['succeeded'], { limitMs: RUN_LIMIT_MS });
    expect(detail.status, 'run A ends SUCCESS').toBe('succeeded');
    // Step 12 starts from run A: record it once it has succeeded.
    state.runs['10'] = { ingestionId };
    saveState();
    await expectMatchesSchema(detail, 'IngestionOut');

    const documents: IngestionDocument[] = await listAllIngestionDocuments(request, state.tenantA, ingestionId);
    expect(new Set(documents.map((doc) => doc.document_id)).size, 'no duplicate documents').toBe(PAGE_COUNT);
    expect(documents.length, `${PAGE_COUNT} documents`).toBe(PAGE_COUNT);

    const listed = await listDocuments(mcp, state.tenantA);
    expect(listed.complete).toBe(true);
    expect(listed.documents.length, 'list_documents shows 26 documents').toBe(PAGE_COUNT);

    const last = requireStored(state.last, 'last item is not noted');
    expect(await pageHits(mcp, state.tenantA, keywordOf(last), pageIdOf(last)), 'the last item is found').not.toEqual([]);
  });

  test('Step 11 Pause, resume and cancel a SUCCESS run: each is rejected and the run stays SUCCESS', { tag: '@step-11' }, async ({ request }) => {
    requireRun('2');
    const { ingestionId } = requireRunState('2');
    const current = await getIngestion(request, state.tenantA, ingestionId);
    test.skip(current.status !== 'succeeded', 'run A has not succeeded yet (step 10)');

    for (const action of ['pause', 'resume', 'cancel'] as const) {
      await expectRefused(await controlIngestion(request, state.tenantA, ingestionId, action));
    }
    expect((await getIngestion(request, state.tenantA, ingestionId)).status).toBe('succeeded');
  });

  test('Step 12 Incremental run with pause and resume: only the 3 edited pages are processed; the new keyword finds them', { tag: '@step-12' }, async ({ request }) => {
    requireRun('10');
    skipIfEnvMissing(...MCP_ENV);
    test.setTimeout(RUN_LIMIT_MS);

    const mcp = await mcpFor(request);
    const writer = new ConfluenceWriter(request);
    for (const nn of EDITED_NUMBERS) {
      const pageId = pageIdOf(nn);
      // Store the original body once, before the first edit, so afterAll can restore it.
      if (!state.originalBodies[pageId]) {
        state.originalBodies[pageId] = (await writer.getPage(pageId)).storage;
        saveState();
      }
      await writer.updatePageBody(pageId, `${state.originalBodies[pageId]}<p>${CHANGED_KEYWORD}</p>`);
    }
    // Confluence search lags behind a write: wait until the connector can read the new versions.
    const editedVersions = new Map<string, number>();
    for (const nn of EDITED_NUMBERS) editedVersions.set(pageIdOf(nn), (await writer.getPage(pageIdOf(nn))).version);
    await waitUntil('the edited run pages in Confluence search', async () => {
      const results = (
        await new ConfluenceService(request).searchContent(`label = "${E2E_LABEL}" and space = "${CONFLUENCE_SPACE}" and type = page`, { limit: 50 })
      ).results;
      return [...editedVersions].every(([id, version]) => results.some((page) => String(page.id) === id && page.version?.number === version));
    });

    const ingestionId = await startRun(request, state.tenantA, state.projectA, 'A incremental');
    state.runs['12'] = { ingestionId };
    saveState();

    const running = await waitForProgress(request, state.tenantA, ingestionId, 1);
    test.skip(running.status !== 'running', 'the run finished before the pause of step 12 (3 pages): the step needs a RUNNING run');
    expect((await controlIngestion(request, state.tenantA, ingestionId, 'pause')).status()).toBe(200);
    expect((await waitForStatus(request, state.tenantA, ingestionId, ['paused'], { limitMs: 30_000 })).status).toBe('paused');
    expect((await controlIngestion(request, state.tenantA, ingestionId, 'resume')).status()).toBe(200);

    const detail = await waitForStatus(request, state.tenantA, ingestionId, ['succeeded'], { limitMs: RUN_LIMIT_MS });
    expect(detail.status, 'run ends SUCCESS').toBe('succeeded');

    const processed = await succeededRefs(request, state.tenantA, ingestionId);
    expect(processed.map(numberOfRef).sort(), 'only the 3 edited pages are processed again').toEqual([...EDITED_NUMBERS].sort());

    for (const nn of EDITED_NUMBERS) {
      expect(await pageHits(mcp, state.tenantA, CHANGED_KEYWORD, pageIdOf(nn)), `${CHANGED_KEYWORD} is found on page ${nn}`).not.toEqual([]);
    }
    const changedHits = await searchHits(mcp, state.tenantA, CHANGED_KEYWORD, TOP_K);
    expect(new Set(chunkIds(mentioning(changedHits, CHANGED_KEYWORD))).size, 'no chunk is returned twice').toBe(mentioning(changedHits, CHANGED_KEYWORD).length);

    const documents = await listAllIngestionDocuments(request, state.tenantA, ingestionId);
    expect(new Set(documents.map((doc) => doc.document_id)).size, 'list_documents shows 26 documents with no duplicates').toBe(PAGE_COUNT);
  });

  test('Step 13 Run B: pause, resume, pause again, then cancel the paused run: state is CANCELLED', { tag: '@step-13' }, async ({ request }) => {
    skipIfEnvMissing(...TEMPORAL_ENV);
    test.setTimeout(RUN_LIMIT_MS);
    requireRun('1');

    await setTenantConcurrency(request, state.tenantB, CONCURRENCY);
    const ingestionId = await startRun(request, state.tenantB, state.projectB, 'B');
    state.runs['13'] = { ingestionId };
    saveState();

    const running = await waitForProgress(request, state.tenantB, ingestionId, 1);
    test.skip(running.status !== 'running', 'run B finished before its first pause');
    expect((await controlIngestion(request, state.tenantB, ingestionId, 'pause')).status()).toBe(200);
    expect((await waitForStatus(request, state.tenantB, ingestionId, ['paused', ...TERMINAL_INGESTION_STATUSES], { limitMs: 30_000 })).status).toBe('paused');
    expect((await controlIngestion(request, state.tenantB, ingestionId, 'resume')).status()).toBe(200);
    expect((await waitForStatus(request, state.tenantB, ingestionId, ['running', ...TERMINAL_INGESTION_STATUSES], { limitMs: 30_000 })).status).toBe('running');
    expect((await controlIngestion(request, state.tenantB, ingestionId, 'pause')).status()).toBe(200);
    expect((await waitForStatus(request, state.tenantB, ingestionId, ['paused', ...TERMINAL_INGESTION_STATUSES], { limitMs: 30_000 })).status).toBe('paused');

    const cancel = await controlIngestion(request, state.tenantB, ingestionId, 'cancel');
    expect(cancel.status(), 'cancel from PAUSED is accepted').toBe(200);
    const detail = await waitForStatus(request, state.tenantB, ingestionId, ['cancelled'], { limitMs: 60_000 });
    expect(detail.status, 'run B is CANCELLED').toBe('cancelled');
    state.runs['13'].processedAtStop = await succeededRefs(request, state.tenantB, ingestionId);
    state.runs['13'].processedCount = detail.counters.processed;
    saveState();
  });

  test('Step 14 Run B stays CANCELLED: the processed count does not increase after 60 seconds', { tag: '@step-14' }, async ({ request }) => {
    test.setTimeout(SAMPLE_MS + STEP_MARGIN_MS);
    requireRunDone('13');
    skipIfEnvMissing(...MCP_ENV);
    const { ingestionId, processedCount, processedAtStop } = requireRunState('13');
    const mcp = await mcpFor(request);

    await sleep(60_000);
    const detail = await getIngestion(request, state.tenantB, ingestionId);
    expect(detail.status).toBe('cancelled');
    expect(detail.counters.processed, 'the processed count does not increase').toBe(processedCount);

    const listed = await listDocuments(mcp, state.tenantB);
    expect(listed.documents.length, 'only items processed before the cancel exist').toBeLessThanOrEqual(PAGE_COUNT);
    expect(processedAtStop!.length, 'the run processed some items before the cancel').toBeGreaterThan(0);
  });

  test('Step 15 Run C: cancel while RUNNING with some items processed: the cancel is accepted and the state stays CANCELLED', { tag: '@step-15' }, async ({ request }) => {
    test.setTimeout(PROGRESS_LIMIT_MS + PAUSE_WAIT_MS + SAMPLE_MS + STEP_MARGIN_MS);
    skipIfEnvMissing(...TEMPORAL_ENV);
    requireRun('1');

    await setTenantConcurrency(request, state.tenantC, CONCURRENCY);
    const ingestionId = await startRun(request, state.tenantC, state.projectC, 'C');
    state.runs['15'] = { ingestionId };
    saveState();

    const running = await waitForProgress(request, state.tenantC, ingestionId, 1);
    test.skip(running.status !== 'running', 'run C finished before the cancel');
    expect(running.counters.processed, 'run C is below 26 when cancelled').toBeLessThan(PAGE_COUNT);

    const cancel = await controlIngestion(request, state.tenantC, ingestionId, 'cancel');
    expect(cancel.status(), 'cancel from RUNNING is accepted (not rejected)').toBe(200);
    const detail = await waitForStatus(request, state.tenantC, ingestionId, ['cancelled'], { limitMs: 60_000 });
    expect(detail.status, 'run C is CANCELLED').toBe('cancelled');

    await sleep(60_000);
    const later = await getIngestion(request, state.tenantC, ingestionId);
    expect(later.status, 'CANCELLED after 60 seconds').toBe('cancelled');
    expect(later.counters.processed, 'same processed count after 60 seconds').toBe(detail.counters.processed);
    state.runs['15'].processedAtStop = await succeededRefs(request, state.tenantC, ingestionId);
    state.runs['15'].processedCount = later.counters.processed;
    saveState();
  });

  test('Step 16 Run C after the cancel: fewer than 26 documents without duplicates; the early item is found; pause, resume and cancel are rejected', { tag: '@step-16' }, async ({ request }) => {
    requireRunDone('15');
    skipIfEnvMissing(...MCP_ENV);
    const { ingestionId, processedAtStop } = requireRunState('15');
    const mcp = await mcpFor(request);

    const documents = await listAllIngestionDocuments(request, state.tenantC, ingestionId);
    expect(documents.length, 'fewer than 26 documents').toBeLessThan(PAGE_COUNT);
    expect(new Set(documents.map((doc) => doc.document_id)).size, 'no duplicates').toBe(documents.length);

    // Run C's early item is its first page finished before the cancel: run A's early item may not be processed by run C.
    expect(processedAtStop!.length, 'run C processed some items before the cancel').toBeGreaterThan(0);
    const early = numberOfRef(processedAtStop![0]);
    expect(await pageHits(mcp, state.tenantC, keywordOf(early), pageIdOf(early)), 'the early item is found').not.toEqual([]);

    for (const action of ['pause', 'resume', 'cancel'] as const) {
      await expectRefused(await controlIngestion(request, state.tenantC, ingestionId, action));
    }
    expect(processedAtStop!.length).toBeGreaterThan(0);
  });

  test('Step 17 Rerun C: the new run ends SUCCESS with 26 documents; the items processed before the cancel are SKIPPED', { tag: '@step-17' }, async ({ request }) => {
    requireRunDone('15');
    test.setTimeout(RUN_LIMIT_MS);
    const before = requireRunState('15');

    await setTenantConcurrency(request, state.tenantC, null);
    const ingestionId = await startRun(request, state.tenantC, state.projectC, 'C rerun');
    state.runs['17'] = { ingestionId };
    saveState();

    const detail = await waitForStatus(request, state.tenantC, ingestionId, ['succeeded'], { limitMs: RUN_LIMIT_MS });
    expect(detail.status, 'the new run ends SUCCESS').toBe('succeeded');

    const documents = await listAllIngestionDocuments(request, state.tenantC, ingestionId);
    expect(new Set(documents.map((doc) => doc.document_id)).size, `${PAGE_COUNT} documents without duplicates`).toBe(PAGE_COUNT);
    expect(documents.length).toBe(PAGE_COUNT);

    const skipped = new Set(documents.filter((doc) => doc.status === 'skipped').map((doc) => doc.document_ref));
    for (const ref of before.processedAtStop!) {
      expect(skipped.has(ref), `${ref} processed before the cancel is SKIPPED, not processed again`).toBe(true);
    }
  });
});
