// HARBORRAG-1372 (E2E-FLOW-LOCAL-03): Local ingestion of 120 files, controlled through the API: PENDING -> resume rejected
// -> pause -> PAUSED (no progress) -> resume -> pause/resume across API and worker restarts -> worker stopped mid-run ->
// SUCCESS -> incremental run with pause/resume -> run B cancelled over the API -> run C cancelled from RUNNING -> rerun.
//
// Test case for readers: docs/local/HARBORRAG-1372-e2e-local-control.md (step table, data, deviations from the ticket).
//
// DESTRUCTIVE: the flow stops the Temporal worker and restarts the API container (see services/docker/StackControl.ts).
// It runs only with HARBORRAG_DESTRUCTIVE_TESTS=true. Stop and start commands come from HARBORRAG_CONTROL_<SERVICE>_STOP and
// _START when set; otherwise the containers are found by their compose label. Every service the run stops is started again
// in afterAll, also when a step fails.
//
// The steps share one run state and run in order (one worker, one run id). A step whose earlier step failed is skipped.
// Step numbers are the ticket's. Run: `npx playwright test <this file> --project=api --workers=1 --reporter=line`.
// A single step needs HARBORRAG_E2E_RUN_ID of the run that made its data, and the earlier steps must have passed in it.
//
// Environment (names only; values stay in .env): HARBORRAG_DESTRUCTIVE_TESTS, HARBORRAG_E2E_LOCAL_ROOT,
// HARBORRAG_E2E_LOCAL_ROOT_IN_WORKER, TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE, QDRANT_URL, HARBORRAG_MCP_URL,
// HARBORRAG_E2E_MCP_TOKEN, HARBORRAG_E2E_KEEP_DATA (optional), HARBORRAG_CONTROL_WORKER_STOP/_START (optional).

import fs from 'node:fs';
import path from 'node:path';
import { test, expect, request as playwrightRequest, type APIRequestContext } from '@playwright/test';
import { listAllIngestionDocuments, type IngestionDocument } from '../../../../../src/api/services/IngestionDocuments';
import {
  cleanupProject,
  ensureConnection,
  ensureProject,
  startIngestion,
  TERMINAL_INGESTION_STATUSES
} from '../../../../../src/api/services/IngestionRunner';
import {
  controlIngestion,
  readRun,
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

// ---- Fixture data (ticket HARBORRAG-1372) ----

/** Files of 09_bulk (fixtures/local/09_bulk): bulk_0001.md .. bulk_0120.md, keyword LOC-BULK-0001 .. LOC-BULK-0120. */
const BULK_COUNT = 120;
const bulkFile = (i: number) => `bulk_${String(i).padStart(4, '0')}.md`;
const keywordOf = (i: number) => `LOC-BULK-${String(i).padStart(4, '0')}`;
const EARLY_REL = bulkFile(1);
const EARLY_KW = keywordOf(1);
const LAST_REL = bulkFile(BULK_COUNT);
const LAST_KW = keywordOf(BULK_COUNT);
/** Step 16 appends FALCON to these ten files. */
const EDITED = Array.from({ length: 10 }, (_, index) => bulkFile(index + 1));
const FALCON = 'Changed-Falcon-7001';

const KEYS = ['a', 'b', 'c'] as const;
type Key = (typeof KEYS)[number];

/** Ticket message per reply key (prefix). The API answers 409 invalid_state instead: see the wording test. */
const TC_TEXT: Array<[string, string]> = [
  ['resume_queued', 'The ingestion task is not paused.'],
  ['pause_paused', 'The ingestion task is already paused.'],
  ['resume_running', 'The ingestion task is already running.'],
  ['finished_', 'The ingestion task is already complete.']
];

const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_E2E_MCP_TOKEN'];
const IDLE_MS = 60_000;
const RUN_LIMIT_MS = 15 * 60_000;
const FLOW_LIMIT_MS = 25 * 60_000;

type Reply = { status: number; body: string };

type State = {
  runId: string;
  tenant: string;
  project: string;
  connections: Record<Key, string>;
  graph?: string;
  scopes: Partial<Record<Key, string>>;
  /** Run A: started in step 1, finished in step 14. */
  runA?: string;
  /** Step 3 paused run A while it was queued (finding C). When false, step 4 pauses it once it runs. */
  pausedWhileQueued?: boolean;
  /** Processed count of run A while PAUSED (step 7), checked again after the restarts (step 9). */
  pausedAt?: number;
  /** Step 16: incremental run of connection a. */
  runEdit?: string;
  /** Step 17: run B (API only). */
  runB?: string;
  /** Step 19: run C, cancelled from RUNNING. */
  runC?: string;
  /** Step 21: rerun of connection c. */
  runCAgain?: string;
  /** Source items of connection c in Qdrant after its cancel (step 20). */
  cBefore?: string[];
  /** Status code and the first 300 characters of each control answer, for the wording test. */
  replies: Record<string, Reply>;
  /** Title of the first step that failed; later steps skip. */
  failedStep?: string;
};

const { state, save } = createRunContext<State>('e2e-local-1372', (runId) => ({
  runId,
  tenant: config.local.sharedTenant,
  project: `e2e-local-f03-${runId}`,
  connections: { a: `f03-a-${runId}`, b: `f03-b-${runId}`, c: `f03-c-${runId}` },
  scopes: {},
  replies: {}
}));

const source = new LocalSource(state.runId);
const bulkRoot = () => path.join(source.runDir, 'bulk_work');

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

/** source_scope_id of a connection. The graph makes its DataSource a little after the run starts, so poll for it. */
async function scopeOf(key: Key): Promise<string> {
  const cached = state.scopes[key];
  if (cached) return cached;
  const ref = `${state.project}/${state.connections[key]}`;
  const graph = await graphName();
  const scope = await pollUntil(
    async () => scopeIdOf(graph, ref).catch(() => ''),
    (value) => value !== '',
    60_000,
    2_000,
    `DataSource of ${ref}`
  );
  state.scopes[key] = scope;
  save();
  return scope;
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

/** Qdrant and the graph are written a little after a run reports succeeded: poll up to 30 s. */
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

/** Records the answer of a control call under `key` and checks that the run refused it (409) and kept its status. */
async function rejected(request: APIRequestContext, runId: string, action: ControlAction, key: string): Promise<void> {
  const before = (await readRun(request, state.tenant, runId)).status;
  const response = await controlIngestion(request, state.tenant, runId, action);
  const body = (await response.text()).slice(0, 300);
  state.replies[key] = { status: response.status(), body };
  save();
  expect(response.status(), `${action} on ${before}: ${body}`).toBe(409);
  expect(body, 'the answer has no stack trace').not.toMatch(/Traceback|File "/);
  expect((await readRun(request, state.tenant, runId)).status, `${action} rejected but the status moved`).toBe(before);
}

/** Status and processed count before and after a quiet wait. */
async function idleReadings(request: APIRequestContext, runId: string, ms = IDLE_MS) {
  const first = await runState(request, state.tenant, runId);
  await sleep(ms);
  const second = await runState(request, state.tenant, runId);
  return { first, second };
}

function needRunA(): string {
  test.skip(!state.runA, 'step 1 must start run A first');
  return state.runA as string;
}

function needStep<T>(value: T | undefined, what: string): T {
  test.skip(value === undefined, what);
  return value as T;
}

/** Items of a run from the documents list, with the given status. */
function refsWith(documents: IngestionDocument[], status: string): string[] {
  return documents.filter((doc) => doc.status === status).map((doc) => doc.document_ref).sort();
}

// ---- Spec ----

test.describe('HARBORRAG-1372 Local control E2E', { tag: ['@HARBORRAG-1372', '@e2e', '@local'] }, () => {
  test.skip(!config.v2.destructiveEnabled, 'HARBORRAG_DESTRUCTIVE_TESTS is not true: the flow stops the worker and restarts the API');
  test.describe.configure({ timeout: FLOW_LIMIT_MS });

  let stopKeepAwake: (() => void) | undefined;
  // A worker that saw a failed step (or a step failed in the run) keeps the project and the run folder for inspection.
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
      // Playwright starts a new worker after a failure and runs afterAll here, so the services come back here.
      if (stackCtl) await stackCtl.ensureAllUp();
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

  // ---- Run A: queued -> paused -> running -> restarts -> succeeded ----

  test('Step 1 Worker down: run A starts and stays queued (PENDING)', { tag: '@step-1' }, async ({ request }) => {
    expect(await apiReady(), 'the API answers /readyz before the flow').toBe(true);
    expect(stack().isUp('worker'), 'the worker runs before the flow').toBe(true);

    source.stage('09_bulk', 'bulk_work');
    await ensureProject(request, state.tenant, state.project, `qa-e2e F03 local ${state.runId}`);
    for (const key of KEYS) {
      await ensureConnection(request, state.tenant, state.project, state.connections[key], source.connectionBody(`F03 ${key}`, bulkRoot()));
      await setConnectionConcurrency(request, state.tenant, state.project, state.connections[key], 1);
    }

    await stack().stop('worker');
    const started = await startIngestion(request, state.tenant, state.project, state.connections.a);
    state.runA = started.ingestion_id;
    save();

    await sleep(5_000);
    expect((await runState(request, state.tenant, state.runA)).status).toBe('queued');
  });

  test('Step 2 Resume while queued: rejected with 409, status stays queued', { tag: '@step-2' }, async ({ request }) => {
    const runA = needRunA();
    await rejected(request, runA, 'resume', 'resume_queued');
  });

  test('Step 3 Pause while queued with the worker down: accepted, status PAUSED', { tag: '@step-3' }, async ({ request }) => {
    const runA = needRunA();
    test.fail(true, 'Finding C (HARBORRAG-1525): pause of a queued run with the worker down answers 503 dependency_unavailable after 30 s; the ticket expects PAUSED');
    await accepted(request, runA, 'pause', 'pause_queued');
    await waitForStatus(request, state.tenant, runA, ['paused'], 30_000);
    state.pausedWhileQueued = true;
    save();
  });

  test('Step 4 Worker up: no work while PAUSED, processed count unchanged', { tag: '@step-4' }, async ({ request }) => {
    const runA = needRunA();
    await stack().start('worker');
    if (!state.pausedWhileQueued) {
      // Adaptation while finding C is open: pause the run as soon as it moves, then watch it.
      const moved = await waitForStatus(request, state.tenant, runA, ['running', 'paused'], 120_000);
      if (moved.status === 'running') await accepted(request, runA, 'pause');
      await waitForStatus(request, state.tenant, runA, ['paused'], 30_000);
    }
    const { first, second } = await idleReadings(request, runA);
    expect({ first: first.status, second: second.status }).toEqual({ first: 'paused', second: 'paused' });
    expect(second.processed).toBe(first.processed);
  });

  test('Step 5 Resume: run A is RUNNING', { tag: '@step-5' }, async ({ request }) => {
    const runA = needRunA();
    await accepted(request, runA, 'resume', 'resume_paused');
    await waitForStatus(request, state.tenant, runA, ['running'], 30_000);
  });

  test('Step 6 Pause while RUNNING: accepted, status PAUSED', { tag: '@step-6' }, async ({ request }) => {
    const runA = needRunA();
    await waitForProcessed(request, state.tenant, runA, 2);
    await accepted(request, runA, 'pause', 'pause_running');
    await waitForStatus(request, state.tenant, runA, ['paused'], 30_000);
  });

  test('Step 7 PAUSED: no progress; early item found in MCP, last item not yet', { tag: '@step-7' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    const runA = needRunA();

    // Finding D: the document in flight at pause time still completes after the API reports PAUSED. Let it settle and
    // keep the drift for the report.
    const atPause = await runState(request, state.tenant, runA);
    await sleep(5_000);
    const settled = await runState(request, state.tenant, runA);
    test.info().annotations.push({ type: 'finding', description: `finding D drift after pause: ${settled.processed - atPause.processed} document(s)` });

    const { first, second } = await idleReadings(request, runA);
    expect({ first: first.status, second: second.status }).toEqual({ first: 'paused', second: 'paused' });
    expect(second.processed).toBe(first.processed);
    expect(second.processed).toBeGreaterThan(0);
    expect(second.processed).toBeLessThan(BULK_COUNT);
    state.pausedAt = second.processed;
    save();

    const scope = await scopeOf('a');
    const early = await searchHits(await mcpClient(), state.tenant, EARLY_KW, 5, { source_scope_id: scope });
    expect(hitPaths(early, EARLY_KW), 'the early item is found while paused').toContain(EARLY_REL);
    const last = await searchHits(await mcpClient(), state.tenant, LAST_KW, 5, { source_scope_id: scope });
    expect(hitPaths(last, LAST_KW), 'the last item is not indexed while paused').not.toContain(LAST_REL);
  });

  test('Step 8 Second pause while PAUSED: rejected with 409, status stays PAUSED', { tag: '@step-8' }, async ({ request }) => {
    const runA = needRunA();
    await rejected(request, runA, 'pause', 'pause_paused');
  });

  test('Step 9 Restart API and worker: run A stays PAUSED, processed count unchanged', { tag: '@step-9' }, async ({ request }) => {
    const runA = needRunA();
    const pausedAt = needStep(state.pausedAt, 'step 7 must pass first');
    await stack().restart('api', apiReady);
    await stack().restart('worker');
    await sleep(5_000);
    const after = await runState(request, state.tenant, runA);
    expect(after.status).toBe('paused');
    expect(after.processed).toBe(pausedAt);
  });

  test('Step 10 Resume after the restarts: RUNNING, processed continues (no reset to 0)', { tag: '@step-10' }, async ({ request }) => {
    const runA = needRunA();
    const pausedAt = needStep(state.pausedAt, 'step 7 must pass first');
    await accepted(request, runA, 'resume', 'resume_after_restart');
    const detail = await waitForStatus(request, state.tenant, runA, ['running', 'succeeded'], 30_000);
    expect(detail.status, 'the resumed run is running').toBe('running');
    expect(detail.counters.processed).toBeGreaterThanOrEqual(pausedAt);
  });

  test('Step 11 Resume while RUNNING: rejected with 409, status stays RUNNING', { tag: '@step-11' }, async ({ request }) => {
    const runA = needRunA();
    await rejected(request, runA, 'resume', 'resume_running');
  });

  test('Step 12 Pause, then resume: PAUSED -> RUNNING, processed not lower', { tag: '@step-12' }, async ({ request }) => {
    const runA = needRunA();
    await accepted(request, runA, 'pause');
    const paused = await waitForStatus(request, state.tenant, runA, ['paused'], 30_000);
    await accepted(request, runA, 'resume');
    const running = await waitForStatus(request, state.tenant, runA, ['running'], 30_000);
    expect(running.counters.processed).toBeGreaterThanOrEqual(paused.counters.processed);
  });

  test('Step 13 Worker stopped while RUNNING: progress stops; after the start no item is processed again', { tag: '@step-13' }, async ({ request }) => {
    const runA = needRunA();
    await stack().stop('worker');
    const { first, second } = await idleReadings(request, runA, 30_000);
    await stack().start('worker');
    expect(second.processed, `progress while the worker was down: ${first.processed} -> ${second.processed}`).toBe(first.processed);
    expect(second.processed, 'the run finished before the worker stop: raise the bulk size').toBeLessThan(BULK_COUNT);
  });

  test('Step 14 Run A ends SUCCESS: 120 documents, no duplicates, last item found', { tag: '@step-14' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    const runA = needRunA();
    const detail = await waitForStatus(request, state.tenant, runA, TERMINAL_INGESTION_STATUSES, RUN_LIMIT_MS);
    expect(detail.status, 'run A succeeds').toBe('succeeded');
    expect(detail.counters.processed).toBe(BULK_COUNT);

    const documents = await listAllIngestionDocuments(request, state.tenant, runA, 'all');
    const refs = documents.map((doc) => doc.document_ref);
    expect(refs.length, 'documents of run A').toBe(BULK_COUNT);
    expect(new Set(refs).size, 'unique documents of run A').toBe(BULK_COUNT);

    const scope = await scopeOf('a');
    const mcpDocs = await eventually(
      () => mcpDocsOf(scope),
      (docs) => docs.length === BULK_COUNT,
      `${BULK_COUNT} documents in list_documents`
    );
    expect(new Set(mcpDocs.map((doc) => doc.document_id)).size, 'no duplicate document in list_documents').toBe(BULK_COUNT);

    const grouped = await qdrantDocs(state.tenant, scope);
    const chunkIds = Object.values(grouped).flat().map((chunk) => String(chunk.chunk_id));
    expect(new Set(chunkIds).size, 'no duplicated chunk in Qdrant').toBe(chunkIds.length);

    const last = await eventually(
      async () => hitPaths(await searchHits(await mcpClient(), state.tenant, LAST_KW, 5, { source_scope_id: scope }), LAST_KW),
      (paths) => paths.includes(LAST_REL),
      `${LAST_KW} returns ${LAST_REL}`
    );
    expect(last).toContain(LAST_REL);
  });

  test('Step 15 Finished run A: pause, resume and cancel each rejected with 409, stays succeeded', { tag: '@step-15' }, async ({ request }) => {
    const runA = needRunA();
    for (const action of ['pause', 'resume', 'cancel'] as const) {
      await rejected(request, runA, action, `finished_a_${action}`);
    }
  });

  test('Step 16 Incremental run with pause and resume: only the 10 edited files processed; search finds them', { tag: '@step-16' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    needRunA();
    for (const rel of EDITED) {
      fs.appendFileSync(path.join(bulkRoot(), rel), `\nEdited in step 16: ${FALCON}.\n`, 'utf8');
    }

    const started = await startIngestion(request, state.tenant, state.project, state.connections.a);
    state.runEdit = started.ingestion_id;
    save();
    await waitForStatus(request, state.tenant, state.runEdit, ['running'], 60_000);
    await accepted(request, state.runEdit, 'pause', 'edit_pause');
    await waitForStatus(request, state.tenant, state.runEdit, ['paused'], 30_000);
    await accepted(request, state.runEdit, 'resume', 'edit_resume');

    const detail = await waitForStatus(request, state.tenant, state.runEdit, TERMINAL_INGESTION_STATUSES, RUN_LIMIT_MS);
    expect(detail.status, 'the incremental run succeeds').toBe('succeeded');
    const documents = await listAllIngestionDocuments(request, state.tenant, state.runEdit, 'all');
    expect(refsWith(documents, 'succeeded'), 'only the edited files are processed again').toEqual([...EDITED].sort());
    expect(refsWith(documents, 'skipped').length).toBe(BULK_COUNT - EDITED.length);

    const scope = await scopeOf('a');
    const paths = await eventually(
      async () => hitPaths(await searchHits(await mcpClient(), state.tenant, FALCON, 20, { source_scope_id: scope }), FALCON),
      (found) => new Set(found).size >= EDITED.length,
      `${FALCON} returns the 10 edited files`
    );
    expect([...new Set(paths)].sort()).toEqual([...EDITED].sort());
    const mcpDocs = await mcpDocsOf(scope);
    expect(mcpDocs.length, 'list_documents keeps 120 documents').toBe(BULK_COUNT);
  });

  // ---- Run B: API only ----

  test('Step 17 Run B over the API: pause, resume, pause, cancel', { tag: '@step-17' }, async ({ request }) => {
    const started = await startIngestion(request, state.tenant, state.project, state.connections.b);
    state.runB = started.ingestion_id;
    save();
    const runB = state.runB;
    await waitForProcessed(request, state.tenant, runB, 1);
    await accepted(request, runB, 'pause', 'api_pause');
    await waitForStatus(request, state.tenant, runB, ['paused'], 30_000);
    await accepted(request, runB, 'resume', 'api_resume');
    await waitForStatus(request, state.tenant, runB, ['running'], 30_000);
    await accepted(request, runB, 'pause');
    await waitForStatus(request, state.tenant, runB, ['paused'], 30_000);
    await accepted(request, runB, 'cancel', 'api_cancel');
    await waitForStatus(request, state.tenant, runB, ['cancelled'], 30_000);
  });

  test('Step 18 Run B stays CANCELLED; stored documents only from before the cancel', { tag: '@step-18' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL');
    const runB = needStep(state.runB, 'step 17 must pass first');
    const { first, second } = await idleReadings(request, runB);
    expect({ first: first.status, second: second.status }).toEqual({ first: 'cancelled', second: 'cancelled' });
    expect(second.processed).toBe(first.processed);

    const stored = Object.keys(await qdrantDocs(state.tenant, await scopeOf('b')));
    expect(stored.length).toBeGreaterThan(0);
    expect(stored.length).toBeLessThanOrEqual(second.processed);
    expect(second.processed).toBeLessThan(BULK_COUNT);
  });

  // ---- Run C: cancel from RUNNING, then rerun ----

  test('Step 19 Cancel run C from RUNNING without pausing: accepted, stays CANCELLED', { tag: '@step-19' }, async ({ request }) => {
    const started = await startIngestion(request, state.tenant, state.project, state.connections.c);
    state.runC = started.ingestion_id;
    save();
    const runC = state.runC;
    await waitForProcessed(request, state.tenant, runC, 1);
    await accepted(request, runC, 'cancel', 'cancel_running');
    await waitForStatus(request, state.tenant, runC, ['cancelled'], 30_000);

    const { first, second } = await idleReadings(request, runC);
    expect({ first: first.status, second: second.status }).toEqual({ first: 'cancelled', second: 'cancelled' });
    expect(second.processed).toBe(first.processed);
    expect(second.processed).toBeGreaterThan(0);
    expect(second.processed).toBeLessThan(BULK_COUNT);
  });

  test('Step 20 Cancelled run C: partial documents, early item found; pause, resume and cancel rejected', { tag: '@step-20' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    const runC = needStep(state.runC, 'step 19 must pass first');
    const scope = await scopeOf('c');
    const mcpDocs = await mcpDocsOf(scope);
    expect(mcpDocs.length).toBeGreaterThan(0);
    expect(mcpDocs.length).toBeLessThan(BULK_COUNT);
    const early = await searchHits(await mcpClient(), state.tenant, EARLY_KW, 5, { source_scope_id: scope });
    expect(hitPaths(early, EARLY_KW)).toContain(EARLY_REL);

    state.cBefore = Object.keys(await qdrantDocs(state.tenant, scope)).sort();
    save();
    for (const action of ['pause', 'resume', 'cancel'] as const) {
      await rejected(request, runC, action, `finished_c_${action}`);
    }
  });

  test('Step 21 Rerun connection c: items done before the cancel are SKIPPED; 120 documents', { tag: '@step-21' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    const cBefore = needStep(state.cBefore, 'step 20 must pass first');
    await setConnectionConcurrency(request, state.tenant, state.project, state.connections.c, null);
    const started = await startIngestion(request, state.tenant, state.project, state.connections.c);
    state.runCAgain = started.ingestion_id;
    save();

    const detail = await waitForStatus(request, state.tenant, state.runCAgain, TERMINAL_INGESTION_STATUSES, RUN_LIMIT_MS);
    expect(detail.status, 'the rerun succeeds').toBe('succeeded');
    const documents = await listAllIngestionDocuments(request, state.tenant, state.runCAgain, 'all');
    const skipped = new Set(refsWith(documents, 'skipped'));
    expect(cBefore.filter((ref) => !skipped.has(ref)), 'items processed before the cancel that were processed again').toEqual([]);

    const scope = await scopeOf('c');
    const mcpDocs = await eventually(
      () => mcpDocsOf(scope),
      (docs) => docs.length === BULK_COUNT,
      `${BULK_COUNT} documents of connection c in list_documents`
    );
    expect(new Set(mcpDocs.map((doc) => doc.document_id)).size, 'no duplicate document of connection c').toBe(BULK_COUNT);
  });

  // ---- Wording ----

  test('Wording: the rejections and the API answers say the ticket text', { tag: '@wording' }, async () => {
    // Known deviation: the API answers 409 invalid_state "cannot <action> an ingestion that is <status>" and 200 for the
    // accepted API actions; the ticket text is the CLI message and HTTP 202. Strict: the test fails when the API starts to
    // say the ticket text, so the expectation is then removed.
    test.fail(true, 'API wording is "cannot <action> an ingestion that is <status>" (invalid_state) and 200, not the ticket text and 202');
    const replies = Object.entries(state.replies);
    test.skip(replies.length === 0, 'no control call recorded yet');
    const wrong: Record<string, string> = {};
    for (const [key, reply] of replies) {
      const expected = TC_TEXT.find(([prefix]) => key.startsWith(prefix))?.[1];
      if (expected && !reply.body.includes(expected)) wrong[key] = reply.body.slice(0, 120);
      if (key.startsWith('api_') && reply.status !== 202) wrong[key] = `status ${reply.status}`;
    }
    expect(wrong).toEqual({});
  });
});
