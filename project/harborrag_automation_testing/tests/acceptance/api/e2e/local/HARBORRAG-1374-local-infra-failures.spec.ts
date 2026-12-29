// HARBORRAG-1374 (E2E-FLOW-LOCAL-05): Local ingestion under infrastructure and file failures. A queued run is cancelled;
// Temporal down -> the start is accepted as QUEUED and the run starts by itself when Temporal is back; broken files ->
// PARTIAL; pause/resume on a PARTIAL run; Qdrant stopped during a run -> PARTIAL -> Qdrant back -> retry-failures -> SUCCESS.
//
// Test case for readers: docs/local/HARBORRAG-1374-e2e-local-infra-failures.md (step table, data, deviations from the ticket).
//
// DESTRUCTIVE: the flow stops the Temporal worker, the Temporal server and Qdrant (see services/docker/StackControl.ts).
// It runs only with HARBORRAG_DESTRUCTIVE_TESTS=true. Every service the run stops is started again in afterAll, also when a
// step fails. The steps share one run state and run in order; a step whose earlier step failed is skipped.
// Run: `npx playwright test <this file> --project=api --workers=1 --reporter=line`.
//
// Environment (names only; values stay in .env): HARBORRAG_DESTRUCTIVE_TESTS, HARBORRAG_E2E_LOCAL_ROOT,
// HARBORRAG_E2E_LOCAL_ROOT_IN_WORKER, TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE, QDRANT_URL, HARBORRAG_MCP_URL,
// HARBORRAG_E2E_MCP_TOKEN, HARBORRAG_E2E_KEEP_DATA (optional), HARBORRAG_CONTROL_TEMPORAL_STOP/_START,
// HARBORRAG_CONTROL_QDRANT_STOP/_START (optional; otherwise the containers are found by their compose label).

import path from 'node:path';
import { test, expect, request as playwrightRequest, type APIRequestContext } from '@playwright/test';
import { listAllIngestionDocuments, type IngestionDocument } from '../../../../../src/api/services/IngestionDocuments';
import {
  cleanupProject,
  ensureConnection,
  ensureProject,
  startIngestion,
  TERMINAL_INGESTION_STATUSES,
  type IngestionDetail
} from '../../../../../src/api/services/IngestionRunner';
import {
  controlIngestion,
  postStart,
  readRun,
  retryFailures,
  runIdsOf,
  runState,
  setConnectionConcurrency,
  waitForProcessed,
  expectStatus as waitForStatus,
  type ControlAction
} from '../../../../../src/api/services/IngestionControl';
import { config } from '../../../../../src/config/env';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { graphDataReader } from '../../../../../src/services/falkor/GraphDataReader';
import { hitPaths, qdrantDocs, scopeIdOf } from '../../../../../src/services/local/LocalChecks';
import { LocalSource } from '../../../../../src/services/local/LocalSource';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { listDocuments, type McpDocument } from '../../../../../src/services/mcp/McpReaders';
import { searchHits } from '../../../../../src/services/mcp/McpVectorSearch';
import { apiReady, StackControl } from '../../../../../src/services/docker/StackControl';
import { keepAwake } from '../../../../../src/services/host/KeepAwake';
import { pollUntil } from '../../../../../src/utils/poll';
import { sleep } from '../../../../../src/utils/sleep';

// ---- Fixture data (ticket HARBORRAG-1374) ----

/** 09_bulk: bulk_0001.md .. bulk_0120.md, keyword LOC-BULK-0001 .. LOC-BULK-0120. Used by connections d, e and h. */
const BULK_COUNT = 120;
const bulkFile = (i: number) => `bulk_${String(i).padStart(4, '0')}.md`;
const bulkKeyword = (i: number) => `LOC-BULK-${String(i).padStart(4, '0')}`;
const BULK_FILES = Array.from({ length: BULK_COUNT }, (_, index) => bulkFile(index + 1));
const LAST_REL = bulkFile(BULK_COUNT);
const LAST_KW = bulkKeyword(BULK_COUNT);

/** 08_errors: good_note.md plus two broken files (no encrypted PDF: see the doc, section 5). */
const GOOD_REL = 'good_note.md';
const GOOD_KW = 'LOC-GOOD-KEY-F001';
const BROKEN_PDF = 'corrupted_broken_contract.pdf';
const BROKEN_DOCX = 'corrupted_report.docx';

/** 14_bulk_with_error: bulk_0001.md .. bulk_0040.md (keyword LOC-MIX-0001 .. LOC-MIX-0040) and one broken PDF. */
const MIX_COUNT = 40;
const MIX_BROKEN = 'corrupted_in_bulk.pdf';

const KEYS = ['d', 'e', 'f', 'g', 'h'] as const;
type Key = (typeof KEYS)[number];
/** Connections with --document-concurrency 1 (the ticket's flag): d, g, h. */
const SERIAL: Key[] = ['d', 'g', 'h'];

const ALREADY_COMPLETE = 'The ingestion task is already complete.';
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_E2E_MCP_TOKEN'];
const IDLE_MS = 60_000;
/** Step 4: a pending run starts by itself after one outbox retry (claim stale after 5 min) plus the start: 10 min is enough. */
const AUTO_START_WAIT_MS = 10 * 60_000;
const RUN_LIMIT_MS = 20 * 60_000;
/** Finding F: with Qdrant down the run keeps running; this is how long the flow waits for PARTIAL before it recovers Qdrant. */
const FINDING_F_WAIT_MS = 240_000;
const FLOW_LIMIT_MS = 45 * 60_000;

type Reply = { status: number; body: string };

type State = {
  runId: string;
  tenant: string;
  project: string;
  connections: Record<Key, string>;
  graph?: string;
  scopes: Partial<Record<Key, string>>;
  /** The main run of each connection, started in its step. */
  runs: Partial<Record<Key, string>>;
  /** Step 11: the retry run of run H. */
  retryRun?: string;
  /** True while this flow has Qdrant stopped (step 8 until step 9 or 11 starts it again). */
  qdrantDown?: boolean;
  /** Processed count of run H at its pause (step 8). */
  hPausedAt?: number;
  /** Failed items of run H (step 9). */
  hFailed?: string[];
  /** Set by step 9 when run H was still running after FINDING_F_WAIT_MS. */
  findingF?: { status: string; processed: number };
  /** Set by step 9 when the product paused run H itself after consecutive failed documents. */
  autoPaused?: { processed: number; failed: number };
  /** Status code and the first 300 characters of each control or start answer, for the wording test. */
  replies: Record<string, Reply>;
  /** Title of the first step that failed; later steps skip. */
  failedStep?: string;
};

const { state, save } = createRunContext<State>('e2e-local-1374', (runId) => ({
  runId,
  tenant: config.local.sharedTenant,
  project: `e2e-local-f05-${runId}`,
  connections: { d: `f05-d-${runId}`, e: `f05-e-${runId}`, f: `f05-f-${runId}`, g: `f05-g-${runId}`, h: `f05-h-${runId}` },
  scopes: {},
  runs: {},
  replies: {}
}));

const source = new LocalSource(state.runId);
const bulkRoot = () => path.join(source.runDir, 'bulk_work');
/** Host folder of a connection: d, e and h read the same 120 files; f reads 08_errors; g reads 14_bulk_with_error. */
function folderOf(key: Key): string {
  if (key === 'f') return path.join(source.runDir, '08_errors');
  if (key === 'g') return path.join(source.runDir, '14_bulk_with_error');
  return bulkRoot();
}

let stackCtl: StackControl | undefined;
function stack(): StackControl {
  stackCtl ??= new StackControl();
  return stackCtl;
}

// ---- Helpers ----

async function graphName(): Promise<string> {
  if (!state.graph) {
    state.graph = requireStored(await graphDataReader.resolveGraphNameForTenant(state.tenant), `no FalkorDB graph for tenant ${state.tenant}`);
    save();
  }
  return state.graph;
}

/** source_scope_id of a connection. The graph makes its DataSource a little after the run starts: poll for it. */
async function scopeOf(key: Key): Promise<string> {
  const cached = state.scopes[key];
  if (cached) return cached;
  const ref = `${state.project}/${state.connections[key]}`;
  const graph = await graphName();
  const scope = await pollUntil(async () => scopeIdOf(graph, ref).catch(() => ''), (value) => value !== '', 60_000, 2_000, `DataSource of ${ref}`);
  state.scopes[key] = scope;
  save();
  return scope;
}

/** source_scope_id of a connection when the graph has its DataSource already, else undefined (no wait). */
async function scopeIfAny(key: Key): Promise<string | undefined> {
  if (state.scopes[key]) return state.scopes[key];
  const found = await scopeIdOf(await graphName(), `${state.project}/${state.connections[key]}`).catch(() => '');
  if (!found) return undefined;
  state.scopes[key] = found;
  save();
  return found;
}

let mcpContext: APIRequestContext | undefined;
let mcp: McpClient | undefined;

/** The MCP client, opened on first use so a missing or wrong MCP setting fails only the MCP steps. */
async function mcpClient(): Promise<McpClient> {
  if (!mcp) {
    mcpContext = await playwrightRequest.newContext();
    const client = new McpClient(mcpContext, config.mcp.url, config.local.mcpToken);
    await client.initialize();
    mcp = client;
  }
  return mcp;
}

/** list_documents of the tenant, kept to one connection's scope. */
async function mcpDocsOf(scope: string): Promise<McpDocument[]> {
  const { documents } = await listDocuments(await mcpClient(), state.tenant);
  return documents.filter((doc) => (doc as McpDocument & { source_scope_id?: string }).source_scope_id === scope);
}

/** Qdrant and the graph are written a little after a run reports its end: poll up to 30 s. */
function eventually<T>(read: () => Promise<T>, done: (value: T) => boolean, what: string): Promise<T> {
  return pollUntil(read, done, 30_000, 2_000, what);
}

/** Records the answer of a control call under `key` and checks that it was accepted (200 or 202). */
async function accepted(request: APIRequestContext, runId: string, action: ControlAction, key?: string): Promise<void> {
  const response = await controlIngestion(request, state.tenant, runId, action);
  const body = (await response.text()).slice(0, 300);
  if (key) {
    state.replies[key] = { status: response.status(), body };
    save();
  }
  expect([200, 202], `${action} answer: ${response.status()} ${body}`).toContain(response.status());
}

/** Records the answer of a control call under `key` and checks that the run refused it (409) and kept its status and counters. */
async function rejected(request: APIRequestContext, runId: string, action: ControlAction, key: string): Promise<void> {
  const before = await readRun(request, state.tenant, runId);
  const response = await controlIngestion(request, state.tenant, runId, action);
  const body = (await response.text()).slice(0, 300);
  state.replies[key] = { status: response.status(), body };
  save();
  expect(response.status(), `${action} on ${before.status}: ${body}`).toBe(409);
  expect(body, 'the answer has no stack trace').not.toMatch(/Traceback|File "/);
  const after = await readRun(request, state.tenant, runId);
  expect({ status: after.status, counters: after.counters }, `${action} rejected but the run moved`).toEqual({
    status: before.status,
    counters: before.counters
  });
}

/** Status and processed count before and after a quiet wait. */
async function idleReadings(request: APIRequestContext, runId: string, ms = IDLE_MS) {
  const first = await runState(request, state.tenant, runId);
  await sleep(ms);
  const second = await runState(request, state.tenant, runId);
  return { first, second };
}

function needRun(key: Key): string {
  test.skip(!state.runs[key], `run ${key} has not started: its step must pass first`);
  return state.runs[key] as string;
}

function needStep<T>(value: T | undefined, what: string): T {
  test.skip(value === undefined, what);
  return value as T;
}

/** Item refs of a run's document list with the given status, sorted. */
function refsWith(documents: IngestionDocument[], status: string): string[] {
  return documents
    .filter((doc) => doc.status === status)
    .map((doc) => doc.document_ref)
    .sort();
}

/** error_category of a document row, when the API gives one. */
function categoryOf(doc: IngestionDocument): string | undefined {
  return (doc as IngestionDocument & { error_category?: string }).error_category;
}

// ---- Spec ----

test.describe('HARBORRAG-1374 Local infra failures E2E', { tag: ['@HARBORRAG-1374', '@e2e', '@local'] }, () => {
  test.skip(!config.v2.destructiveEnabled, 'HARBORRAG_DESTRUCTIVE_TESTS is not true: the flow stops Temporal, Qdrant and the worker');
  test.describe.configure({ timeout: FLOW_LIMIT_MS });

  let stopKeepAwake: (() => void) | undefined;
  // A worker that saw a failed step keeps the project and the run folder for inspection.
  let failedInThisWorker = false;

  test.beforeAll(() => {
    skipIfEnvMissing('HARBORRAG_E2E_LOCAL_ROOT', 'HARBORRAG_E2E_LOCAL_ROOT_IN_WORKER', 'TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE');
    stopKeepAwake = keepAwake();
  });

  test.beforeEach(() => {
    if (state.failedStep) test.skip(true, `earlier step failed: ${state.failedStep}`);
  });

  // eslint-disable-next-line no-empty-pattern -- Playwright requires the destructuring pattern for the fixtures argument
  test.afterEach(({}, testInfo) => {
    if (testInfo.status === 'skipped' || testInfo.status === testInfo.expectedStatus) return;
    failedInThisWorker = true;
    if (!state.failedStep) {
      state.failedStep = testInfo.title;
      save();
    }
  });

  test.afterAll(async () => {
    try {
      // ensureAllUp starts every service that is down, also one this worker did not stop: afterAll can run in a new worker.
      await stack().ensureAllUp();
    } finally {
      stopKeepAwake?.();
      if (mcpContext) await mcpContext.dispose();
    }
    if (config.local.keepData) return;
    if (failedInThisWorker || state.failedStep) {
      test.info().annotations.push({ type: 'cleanup', description: `a step failed: project ${state.project} and ${source.runDir} are kept` });
      return;
    }
    const context = await playwrightRequest.newContext({ baseURL: config.apiBaseUrl });
    try {
      const summary = await cleanupProject(context, state.tenant, state.project);
      if (!summary.deleted) test.info().annotations.push({ type: 'cleanup', description: `project not removed: ${JSON.stringify(summary)}` });
    } finally {
      await context.dispose();
      source.remove();
    }
  });

  // ---- D: queued -> cancel ----

  test('Step 1 Worker down: run D starts and stays queued (PENDING)', { tag: '@step-1' }, async ({ request }) => {
    expect(await apiReady(), 'the API answers /readyz before the flow').toBe(true);
    expect(stack().isUp('worker'), 'the worker runs before the flow').toBe(true);

    source.stage('09_bulk', 'bulk_work');
    source.stage('08_errors');
    source.stage('14_bulk_with_error');
    await ensureProject(request, state.tenant, state.project, `qa-e2e F05 local ${state.runId}`);
    for (const key of KEYS) {
      await ensureConnection(request, state.tenant, state.project, state.connections[key], source.connectionBody(`F05 ${key}`, folderOf(key)));
      if (SERIAL.includes(key)) await setConnectionConcurrency(request, state.tenant, state.project, state.connections[key], 1);
    }

    await stack().stop('worker');
    const started = await startIngestion(request, state.tenant, state.project, state.connections.d);
    state.runs.d = started.ingestion_id;
    save();

    await sleep(5_000);
    expect((await runState(request, state.tenant, started.ingestion_id)).status).toBe('queued');
  });

  test('Step 2 Cancel queued run D: accepted; after the worker starts it stays CANCELLED with no document', { tag: '@step-2' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    const runD = needRun('d');
    const response = await controlIngestion(request, state.tenant, runD, 'cancel');
    state.replies.cancel_queued = { status: response.status(), body: (await response.text()).slice(0, 300) };
    save();
    // The worker goes back up here in any case: steps 4 and later need it.
    await stack().start('worker');
    await waitForStatus(request, state.tenant, runD, ['cancelled'], 120_000);

    const { first, second } = await idleReadings(request, runD);
    expect({ first: first.status, second: second.status }).toEqual({ first: 'cancelled', second: 'cancelled' });
    expect(first.processed, 'processed count after the cancel').toBe(0);
    expect(second.processed, 'processed count after a quiet minute').toBe(0);

    // The graph may hold no DataSource for a run that never started: then there is nothing to find.
    const scope = await scopeIfAny('d');
    if (scope) {
      expect(Object.keys(await qdrantDocs(state.tenant, scope)), 'Qdrant holds no file for run D').toEqual([]);
      expect(await mcpDocsOf(scope), 'list_documents holds no document for run D').toEqual([]);
    }
    // Finding G (HARBORRAG-1740): the run ends CANCELLED but the cancel answered 503 with the worker down. The answer is
    // checked last, so the state checks above ran and the flow goes on.
    if (response.status() === 503) {
      test.fail(true, 'Finding G (HARBORRAG-1740): cancel of a queued run answers 503 dependency_unavailable while the worker is down; the run ends cancelled anyway');
    }
    expect([200, 202], `cancel answer: ${response.status()} ${state.replies.cancel_queued.body}`).toContain(response.status());
  });

  // ---- E: Temporal down -> accepted as queued, 409 on repeat, auto-start when Temporal is back ----

  test('Step 3 Temporal down: start accepted as QUEUED (202); repeat start is 409 already_running naming run E', { tag: '@step-3' }, async ({ request }) => {
    await stack().stop('temporal');

    const first = await postStart(request, state.tenant, state.project, state.connections.e);
    const firstFull = await first.text();
    const firstBody = firstFull.slice(0, 300);
    state.replies.e_start = { status: first.status(), body: firstBody };
    save();
    if (first.status() === 503) {
      // Finding E (HARBORRAG-1526): the ticket says 202 queued. Run 3 showed the run was accepted anyway and ran to the end
      // once Temporal was back. Temporal goes up here and the run of this start is found, so step 4 checks that it succeeds.
      test.fail(true, 'Finding E (HARBORRAG-1526): start with Temporal down answers 503 dependency_unavailable; the ticket says 202 queued');
      await stack().start('temporal');
      state.runs.e = (await runIdsOf(request, state.tenant, state.project, state.connections.e))[0];
      save();
    }
    expect(firstBody, 'the start answers no stack trace').not.toMatch(/Traceback|File "/);
    expect(first.status(), `start with Temporal down: ${firstBody}`).toBe(202);
    const started = JSON.parse(firstFull) as { ingestion_id: string; status: string };
    expect(started.status).toBe('queued');
    state.runs.e = started.ingestion_id;
    save();

    const detail = (await readRun(request, state.tenant, started.ingestion_id)) as IngestionDetail & { finished_at?: unknown };
    expect(detail.status).toBe('queued');
    expect(detail.finished_at ?? null, 'a queued run has no finished_at').toBeNull();

    const again = await postStart(request, state.tenant, state.project, state.connections.e);
    const againBody = (await again.text()).slice(0, 300);
    state.replies.e_repeat = { status: again.status(), body: againBody };
    save();
    expect(again.status(), `repeat start: ${againBody}`).toBe(409);
    expect(againBody).toContain('already_running');
    expect(againBody, '409 names the pending run').toContain(started.ingestion_id);
  });

  test('Step 4 Temporal back: run E starts by itself and ends SUCCESS', { tag: '@step-4' }, async ({ request }) => {
    const runE = needRun('e');
    await stack().start('temporal');
    // No new request: the pending run must start by itself once Temporal is back. The outbox retries a start that failed
    // only when its claim is stale (SUBMISSION_CLAIM_STALE_AFTER, 5 min): AUTO_START_WAIT_MS covers that one retry.
    let started = true;
    try {
      await waitForStatus(request, state.tenant, runE, ['running', 'succeeded', 'failed'], AUTO_START_WAIT_MS);
    } catch {
      started = false;
    }
    if (!started) {
      // Finding E, part 2 (no ticket yet): the run stays queued for AUTO_START_WAIT_MS after Temporal is back.
      test.fail(true, 'Finding E (part 2): run E stays queued for AUTO_START_WAIT_MS after Temporal is back');
      throw new Error(`run ${runE} did not start by itself within ${AUTO_START_WAIT_MS} ms`);
    }
    const detail = await waitForStatus(request, state.tenant, runE, TERMINAL_INGESTION_STATUSES, RUN_LIMIT_MS);
    expect(detail.status, 'run E succeeds').toBe('succeeded');
    expect(detail.counters.failed).toBe(0);

    const documents = await listAllIngestionDocuments(request, state.tenant, runE, 'all');
    const refs = documents.map((doc) => doc.document_ref);
    expect(refs.length, 'documents of run E').toBe(BULK_COUNT);
    expect(new Set(refs).size, 'no duplicate document of run E').toBe(BULK_COUNT);
  });

  // ---- F: broken files -> PARTIAL ----

  test('Step 5 Broken files: run F ends PARTIAL; good_note SUCCESS; the two broken files FAILED with a category', { tag: '@step-5' }, async ({ request }) => {
    const started = await startIngestion(request, state.tenant, state.project, state.connections.f);
    state.runs.f = started.ingestion_id;
    save();
    const detail = await waitForStatus(request, state.tenant, started.ingestion_id, TERMINAL_INGESTION_STATUSES, RUN_LIMIT_MS);
    const documents = await listAllIngestionDocuments(request, state.tenant, started.ingestion_id, 'all');

    // PARTIAL = the run ends succeeded with failed items.
    expect(detail.status).toBe('succeeded');
    expect(detail.counters.failed, `failed items: ${JSON.stringify(detail.counters)}`).toBeGreaterThanOrEqual(2);
    expect(refsWith(documents, 'succeeded')).toContain(GOOD_REL);
    expect(refsWith(documents, 'failed')).toEqual(expect.arrayContaining([BROKEN_PDF, BROKEN_DOCX]));
    const failedRows = documents.filter((doc) => doc.status === 'failed');
    for (const row of failedRows) {
      expect.soft(categoryOf(row), `failed document without error_category: ${row.document_ref}`).toBeTruthy();
    }
    const categories = [...new Set(failedRows.map((row) => categoryOf(row) ?? ''))];
    test.info().annotations.push({ type: 'categories', description: categories.join(', ') });
  });

  test('Step 6 vector_search finds the good file; list_documents has no broken file; pause, resume and cancel rejected', { tag: '@step-6' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    const runF = needRun('f');
    const scope = await scopeOf('f');
    const hits = await searchHits(await mcpClient(), state.tenant, GOOD_KW, 5, { source_scope_id: scope });
    expect(hitPaths(hits, GOOD_KW), 'the good file is found').toContain(GOOD_REL);

    // list_documents shows titles, not file names: the good file is "Good note" (run 3); the broken files are not listed.
    const titles = (await mcpDocsOf(scope)).map((doc) => doc.title);
    expect(titles, 'list_documents holds only the good file').toEqual(['Good note']);

    for (const action of ['pause', 'resume', 'cancel'] as const) {
      await rejected(request, runF, action, `finished_f_${action}`);
    }
  });

  // ---- G: bulk with one broken PDF, pause and resume -> PARTIAL ----

  test('Step 7 Bulk with one broken PDF: pause and resume; PARTIAL with 40 documents; the PDF FAILED', { tag: '@step-7' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    const started = await startIngestion(request, state.tenant, state.project, state.connections.g);
    state.runs.g = started.ingestion_id;
    save();
    const runG = started.ingestion_id;
    await waitForProcessed(request, state.tenant, runG, 1, 120_000);
    await accepted(request, runG, 'pause', 'g_pause');
    await waitForStatus(request, state.tenant, runG, ['paused'], 30_000);
    await accepted(request, runG, 'resume', 'g_resume');

    const detail = await waitForStatus(request, state.tenant, runG, TERMINAL_INGESTION_STATUSES, RUN_LIMIT_MS);
    expect(detail.status).toBe('succeeded');
    expect(detail.counters.failed).toBe(1);
    const documents = await listAllIngestionDocuments(request, state.tenant, runG, 'all');
    expect(refsWith(documents, 'failed'), 'only the broken PDF failed').toEqual([MIX_BROKEN]);
    expect(refsWith(documents, 'succeeded').length, 'the markdown documents are stored').toBe(MIX_COUNT);

    const scope = await scopeOf('g');
    const listed = await eventually(
      () => mcpDocsOf(scope),
      (docs) => docs.length === MIX_COUNT,
      `${MIX_COUNT} documents of connection g in list_documents`
    );
    expect(JSON.stringify(listed).toLowerCase()).not.toContain('corrupted');
  });

  // ---- H: Qdrant down mid-run -> PARTIAL -> retry-failures -> all indexed ----

  test('Step 8 Run H paused at half; Qdrant stopped; resume: RUNNING -> PAUSED -> RUNNING', { tag: '@step-8' }, async ({ request }) => {
    const started = await startIngestion(request, state.tenant, state.project, state.connections.h);
    state.runs.h = started.ingestion_id;
    save();
    const runH = started.ingestion_id;

    const half = await waitForProcessed(request, state.tenant, runH, Math.floor(BULK_COUNT / 2), 300_000);
    expect(half.status, 'run H is running at half').toBe('running');
    await accepted(request, runH, 'pause', 'h_pause');
    const paused = await waitForStatus(request, state.tenant, runH, ['paused'], 30_000);
    state.hPausedAt = paused.counters.processed;
    save();

    await stack().stop('qdrant');
    state.qdrantDown = true;
    save();
    const resumed = await controlIngestion(request, state.tenant, runH, 'resume');
    state.replies.h_resume = { status: resumed.status(), body: (await resumed.text()).slice(0, 300) };
    save();
    await waitForStatus(request, state.tenant, runH, ['running', 'succeeded', 'failed'], 30_000);
    // Finding H (no ticket yet): resume with Qdrant down may answer 503 while the run moves on. The answer is checked last.
    if (resumed.status() === 503) {
      test.fail(true, 'Finding H: resume with Qdrant down answers 503 dependency_unavailable; the run moves on anyway');
    }
    expect([200, 202], `resume answer: ${resumed.status()} ${state.replies.h_resume.body}`).toContain(resumed.status());
  });

  test('Step 9 Run H ends PARTIAL: items stored before the pause are SUCCESS, the rest FAILED', { tag: '@step-9' }, async ({ request }) => {
    const runH = needRun('h');
    const pausedAt = needStep(state.hPausedAt, 'step 8 must pass first');

    // With Qdrant down the run does one of two things: the product pauses it after consecutive failed documents
    // (finding I), or it keeps retrying the documents (finding F, config/temporal.yaml). In both, Qdrant comes back so
    // the run can end. test.fail is called only after every check passed: a timeout or a wrong result fails the step.
    let deviation: string | undefined;
    let detail: IngestionDetail | undefined;
    try {
      detail = await waitForStatus(request, state.tenant, runH, ['paused', ...TERMINAL_INGESTION_STATUSES], FINDING_F_WAIT_MS);
    } catch {
      const current = await readRun(request, state.tenant, runH);
      expect(current.status, 'run H is still running with Qdrant down').toBe('running');
      state.findingF = { status: current.status, processed: current.counters.processed };
      save();
      deviation = `Finding F: run H still ${current.status} after ${FINDING_F_WAIT_MS} ms with Qdrant down, not PARTIAL`;
    }

    if (!detail || detail.status === 'paused') {
      await stack().start('qdrant');
      state.qdrantDown = false;
      save();
      if (detail) {
        const { processed, failed } = detail.counters;
        state.autoPaused = { processed, failed };
        save();
        deviation = `Finding I: run H paused itself with Qdrant down (processed ${processed}, failed ${failed}), not PARTIAL`;
        await accepted(request, runH, 'resume', 'h_auto_resume');
      }
      detail = await waitForStatus(request, state.tenant, runH, TERMINAL_INGESTION_STATUSES, RUN_LIMIT_MS);
    }

    const documents = await listAllIngestionDocuments(request, state.tenant, runH, 'all');
    const stored = refsWith(documents, 'succeeded');
    const failed = refsWith(documents, 'failed');
    state.hFailed = failed;
    save();

    expect(stored.length, 'items stored before the pause are SUCCESS').toBeGreaterThanOrEqual(pausedAt);
    expect(stored.length + failed.length, 'every item is SUCCESS or FAILED').toBe(BULK_COUNT);
    expect(detail.status).toBe('succeeded');
    expect(detail.counters.failed, `PARTIAL: failed items. counters ${JSON.stringify(detail.counters)}`).toBeGreaterThan(0);
    const categories = [...new Set(documents.filter((doc) => doc.status === 'failed').map((doc) => categoryOf(doc) ?? ''))];
    test.info().annotations.push({ type: 'categories', description: categories.join(', ') });

    if (deviation) {
      test.info().annotations.push({ type: 'finding', description: deviation });
      test.fail(true, deviation);
      throw new Error(deviation);
    }
  });

  test('Step 10 Run H: pause, resume and cancel rejected with 409; run stays PARTIAL', { tag: '@step-10' }, async ({ request }) => {
    const runH = needRun('h');
    for (const action of ['pause', 'resume', 'cancel'] as const) {
      await rejected(request, runH, action, `finished_h_${action}`);
    }
  });

  test('Step 11 Qdrant back: retry-failures accepted (202) and starts a new run of the failed items', { tag: '@step-11' }, async ({ request }) => {
    const runH = needRun('h');
    if (state.qdrantDown) {
      await stack().start('qdrant');
      state.qdrantDown = false;
      save();
    }
    test.skip(!state.hFailed?.length, 'finding F: run H has no failed items to retry');

    const response = await retryFailures(request, state.tenant, runH);
    const retryFull = await response.text();
    const body = retryFull.slice(0, 300);
    state.replies.retry = { status: response.status(), body };
    save();
    expect(response.status(), `retry-failures: ${body}`).toBe(202);
    const retry = (JSON.parse(retryFull) as { ingestion_id: string }).ingestion_id;
    expect(retry, 'the retry is a new run').not.toBe(runH);
    state.retryRun = retry;
    save();
  });

  test('Step 12 Retry run: ends SUCCESS and processes only the failed items', { tag: '@step-12' }, async ({ request }) => {
    const retry = needStep(state.retryRun, 'step 11 must start the retry run first');
    const failed = needStep(state.hFailed, 'step 9 must pass first');
    const detail = await waitForStatus(request, state.tenant, retry, TERMINAL_INGESTION_STATUSES, RUN_LIMIT_MS);
    expect(detail.status).toBe('succeeded');
    expect(detail.counters.failed).toBe(0);

    const documents = await listAllIngestionDocuments(request, state.tenant, retry, 'all');
    expect(refsWith(documents, 'succeeded'), 'every failed item succeeds on retry').toEqual([...failed].sort());
    // Items that were done before are listed as skipped at most (as in 1372 step 21): none of them is processed again.
    const others = documents.filter((doc) => !failed.includes(doc.document_ref));
    expect(
      others.filter((doc) => doc.status !== 'skipped').map((doc) => doc.document_ref),
      'items not failed in run H are not processed again'
    ).toEqual([]);
  });

  test('Step 13 Run H: 120 documents in list_documents, no duplicates; every file in Qdrant; last item found', { tag: '@step-13' }, async () => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    needRun('h');
    const scope = await scopeOf('h');

    const listed = await eventually(
      () => mcpDocsOf(scope),
      (docs) => docs.length === BULK_COUNT,
      `${BULK_COUNT} documents of connection h in list_documents`
    );
    expect(new Set(listed.map((doc) => doc.document_id)).size, 'no duplicate document of connection h').toBe(BULK_COUNT);

    const grouped = await qdrantDocs(state.tenant, scope);
    expect(Object.keys(grouped).sort(), 'Qdrant holds every file once').toEqual([...BULK_FILES].sort());
    const chunkIds = Object.values(grouped).flat().map((chunk) => String(chunk.chunk_id));
    expect(new Set(chunkIds).size, 'no duplicated chunk in Qdrant').toBe(chunkIds.length);

    const last = await eventually(
      async () => hitPaths(await searchHits(await mcpClient(), state.tenant, LAST_KW, 5, { source_scope_id: scope }), LAST_KW),
      (paths) => paths.includes(LAST_REL),
      `${LAST_KW} returns ${LAST_REL}`
    );
    expect(last).toContain(LAST_REL);
  });

  // ---- Wording ----

  test('Wording: cancel of a queued run, the finished-run rejections and the retry answer say the ticket text', { tag: '@wording' }, async () => {
    // Known deviation: the API answers 409 invalid_state "cannot <action> an ingestion that is <status>", a cancel of a
    // queued run answers the run body (200), and retry-failures answers the new run (no retry_task_id). Strict: the test
    // fails when the API starts to say the ticket text, so the expectation is then removed.
    test.fail(true, 'API wording: 409 invalid_state "cannot <action> an ingestion that is <status>"; cancel answers the run body; retry answers the new run');
    const replies = Object.entries(state.replies);
    test.skip(replies.length === 0, 'no control call recorded yet');

    const wrong: Record<string, string> = {};
    for (const [key, reply] of replies) {
      if (key === 'cancel_queued' && reply.status < 300 && !reply.body.includes('Cancellation requested')) wrong[key] = reply.body.slice(0, 120);
      if (key.startsWith('finished_') && !reply.body.includes(ALREADY_COMPLETE)) wrong[key] = reply.body.slice(0, 120);
      if (key === 'retry' && !reply.body.includes('retry_task_id')) wrong[key] = reply.body.slice(0, 120);
    }
    expect(wrong).toEqual({});
  });
});
