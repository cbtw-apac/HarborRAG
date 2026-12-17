// HARBORRAG-1373 (E2E-FLOW-LOCAL-04): Local connector over a path that does not exist -> ingestion FAILED -> pause, resume
// and cancel rejected -> no documents -> fix the path -> ingestion SUCCESS -> retrieval.
//
// Test case for readers: docs/local/HARBORRAG-1373-e2e-local-path-failure.md (step table, data, deviations from the ticket).
//
// One connection: first over a folder that does not exist, then (same connection id, edited through the API) over a
// folder with notes_txt.txt. The steps share one run state and run in order; step numbers are the ticket's. A step that
// needs an earlier result skips itself when that step did not produce it.
// Run: one worker, one run id. A single step run with -g needs the HARBORRAG_E2E_RUN_ID of the run that made the data.
//
// Adaptations to the ticket (listed in the doc): the runs go through the HTTP API (not the CLI), "set LOCAL_SOURCE_PATH
// and restart" is a PUT of the same connection with the valid source_path, and the data is a static fixture
// (fixtures/local/04_valid, one file) instead of 01_supported_formats.
//
// Environment (names only; values stay in .env): HARBORRAG_E2E_LOCAL_ROOT, HARBORRAG_E2E_LOCAL_ROOT_IN_WORKER,
// TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE, QDRANT_URL, HARBORRAG_MCP_URL, HARBORRAG_E2E_MCP_TOKEN,
// HARBORRAG_E2E_KEEP_DATA (optional). When CI is set, a missing setting fails the run instead of skipping.

import path from 'node:path';
import { test, expect, request as playwrightRequest, type APIRequestContext } from '@playwright/test';
import { listAllIngestionDocuments, processedRefs } from '../../../../../src/api/services/IngestionDocuments';
import {
  cleanupProject,
  ensureConnection,
  ensureProject,
  getIngestion,
  pollUntilTerminal,
  startIngestion,
  tenantAdminCall
} from '../../../../../src/api/services/IngestionRunner';
import { config } from '../../../../../src/config/env';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { graphDataReader } from '../../../../../src/services/falkor/GraphDataReader';
import { hitPaths, qdrantDocs, scopeIdOf } from '../../../../../src/services/local/LocalChecks';
import { loadManifest, LocalSource } from '../../../../../src/services/local/LocalSource';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { listDocuments } from '../../../../../src/services/mcp/McpReaders';
import { searchHits } from '../../../../../src/services/mcp/McpVectorSearch';

// ---- Fixture data (ticket HARBORRAG-1373) ----

const KEYWORD = loadManifest().formats['notes_txt.txt']; // "LOC-TXT-KEY-3C4D5E", the query of step 6
const VALID_FILE = 'notes_txt.txt';
const CONTROLS = ['pause', 'resume', 'cancel'] as const;
const ALREADY_COMPLETE = 'The ingestion task is already complete.';
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_E2E_MCP_TOKEN'];
const RUN_LIMIT_MS = 5 * 60_000;
// cleanupProject waits up to 300 s for the project to delete; the afterAll hook must outlast that, or the default 30 s kills it.
const CLEANUP_LIMIT_MS = 330_000;

type State = {
  runId: string;
  tenant: string;
  project: string;
  connection: string;
  scope?: string;
  graph?: string;
  /** The failed run of step 1. */
  failedRunId?: string;
  failedStatus?: string;
  /** Status code and body of each control call of step 2. */
  controls?: Record<string, { status: number; body: string }>;
  /** The run of step 5. */
  fixedRunId?: string;
  fixedStatus?: string;
};

const { state, save } = createRunContext<State>('e2e-local-1373', (runId) => ({
  runId,
  tenant: config.local.sharedTenant,
  project: `e2e-local-f04-${runId}`,
  connection: `f04-path-${runId}`
}));

const source = new LocalSource(state.runId);
const missingDir = () => path.join(source.runDir, '04_does_not_exist');

// ---- Helpers ----

async function graphName(): Promise<string> {
  if (!state.graph) {
    state.graph = requireStored(await graphDataReader.resolveGraphNameForTenant(state.tenant), `no FalkorDB graph for tenant ${state.tenant}`);
    save();
  }
  return state.graph;
}

/** source_scope_id of the connection; throws while the graph has no DataSource for it. */
async function scope(): Promise<string> {
  if (!state.scope) {
    state.scope = await scopeIdOf(await graphName(), `${state.project}/${state.connection}`);
    save();
  }
  return state.scope;
}

/** Starts a run of the connection and polls it to a terminal status. */
async function runConnection(request: APIRequestContext) {
  const started = await startIngestion(request, state.tenant, state.project, state.connection);
  const { current } = await pollUntilTerminal(request, state.tenant, started.ingestion_id, started.status, { limitMs: RUN_LIMIT_MS });
  return { ingestionId: started.ingestion_id, status: current };
}

/** The failed run of step 1, or a skip when step 1 did not end the run failed. */
function needFailedRun(): string {
  test.skip(state.failedStatus !== 'failed' || !state.failedRunId, 'step 1 must end the run failed first');
  return state.failedRunId as string;
}

/** The successful run of step 5, or a skip when step 5 did not succeed. */
function needFixedRun(): string {
  test.skip(state.fixedStatus !== 'succeeded' || !state.fixedRunId, 'step 5 must succeed first');
  return state.fixedRunId as string;
}

// ---- Spec ----

test.describe('HARBORRAG-1373 Local path failure E2E', { tag: ['@HARBORRAG-1373', '@e2e', '@local'] }, () => {
  test.describe.configure({ timeout: RUN_LIMIT_MS + 60_000 });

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

  test.beforeAll(() => {
    skipIfEnvMissing('HARBORRAG_E2E_LOCAL_ROOT', 'HARBORRAG_E2E_LOCAL_ROOT_IN_WORKER', 'TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE');
  });

  // Playwright starts a new worker after a failed test and runs afterAll in the old one. Cleaning up then would delete
  // the project the later steps still need, so a worker that saw a failure leaves the data in place (the last worker
  // of the run, if all its steps pass, removes it).
  let failedInThisWorker = false;
  // eslint-disable-next-line no-empty-pattern -- Playwright requires the destructuring pattern for the fixtures argument
  test.afterEach(({}, testInfo) => {
    if (testInfo.status !== testInfo.expectedStatus) failedInThisWorker = true;
  });

  test.afterAll(async () => {
    test.setTimeout(CLEANUP_LIMIT_MS);
    if (mcpContext) await mcpContext.dispose();
    if (config.local.keepData) return;
    if (failedInThisWorker) {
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

  test('Step 1 Missing source path: the run ends FAILED with an error category and no stack trace', { tag: '@step-1' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    await ensureProject(request, state.tenant, state.project, `qa-e2e F04 local ${state.runId}`);
    await ensureConnection(request, state.tenant, state.project, state.connection, source.connectionBody('F04 bad path', missingDir()));

    const run = await runConnection(request);
    state.failedRunId = run.ingestionId;
    state.failedStatus = run.status;
    save();
    expect(run.status, 'a missing source path fails the run').toBe('failed');

    const detail = (await getIngestion(request, state.tenant, run.ingestionId)) as unknown as Record<string, unknown>;
    expect.soft(detail.error_category, 'the run carries an error category').toBeTruthy();
    const text = JSON.stringify(detail);
    expect.soft(text, 'no stack trace in the run body').not.toMatch(/Traceback|File "/);
    test.info().annotations.push({ type: 'error', description: text.slice(0, 1500) });
    const documents = await listAllIngestionDocuments(request, state.tenant, run.ingestionId, 'all');
    expect.soft(processedRefs(documents), 'no document is stored').toEqual([]);
  });

  test('Step 2 Pause, resume and cancel of the FAILED run: each is rejected with 409, the run stays failed', { tag: '@step-2' }, async ({ request }) => {
    const ingestionId = needFailedRun();
    state.controls = {};
    for (const action of CONTROLS) {
      const response = await tenantAdminCall(request, state.tenant, 'POST', `/v1/admin/ingestions/${ingestionId}/${action}`);
      state.controls[action] = { status: response.status(), body: await response.text() };
      save();
      expect.soft(response.status(), `${action} is rejected: ${state.controls[action].body.slice(0, 200)}`).toBe(409);
      expect.soft((await getIngestion(request, state.tenant, ingestionId)).status, `the run is still failed after ${action}`).toBe('failed');
    }
  });

  test('Step 2 (wording) The rejection says "The ingestion task is already complete."', { tag: '@step-2' }, async () => {
    // Known deviation: the API answers 409 invalid_state "cannot <action> an ingestion that is failed"; the ticket text is
    // the CLI/runtime message. The test fails until the API says it (strict: it fails the run when it starts to pass).
    test.fail(true, 'API wording is "cannot <action> an ingestion that is failed" (invalid_state), not the ticket text');
    const controls = state.controls;
    test.skip(!controls, 'step 2 must call pause, resume and cancel first');
    if (!controls) return;
    for (const action of CONTROLS) {
      expect.soft(controls[action].body, `${action} answer`).toContain(ALREADY_COMPLETE);
    }
  });

  test('Step 3 No documents: nothing is stored for the connection (API, Qdrant, MCP list_documents)', { tag: '@step-3' }, async ({ request }) => {
    const failedRunId = needFailedRun();
    expect.soft(await listAllIngestionDocuments(request, state.tenant, failedRunId, 'all'), 'the failed run lists no documents').toEqual([]);

    // The scope exists only when the connection made a DataSource in the graph; when it did, it must hold nothing.
    const scopeId = await scope().catch(() => undefined);
    if (scopeId) {
      expect.soft(Object.keys(await qdrantDocs(state.tenant, scopeId)), 'Qdrant holds no file for the connection').toEqual([]);
      const { documents } = await listDocuments(await mcpClient(), state.tenant);
      expect.soft(documents.filter((doc) => JSON.stringify(doc).includes(scopeId)), 'list_documents shows no document for the connection').toEqual([]);
    }
  });

  test('Step 4 Fix the path: the connection is edited to the valid folder', { tag: '@step-4' }, async ({ request }) => {
    needFailedRun();
    const dir = source.stage('04_valid');
    await ensureConnection(request, state.tenant, state.project, state.connection, source.connectionBody('F04 fixed path', dir));
    const response = await tenantAdminCall(request, state.tenant, 'GET', `/v1/admin/projects/${state.project}/connections/${state.connection}`);
    expect.soft(response.status(), 'the connection can be read').toBe(200);
    const body = await response.text();
    expect.soft(body, 'the connection points at the valid folder').toContain(source.workerPath(dir));
  });

  test('Step 5 Run again: the run ends SUCCESS and stores notes_txt.txt', { tag: '@step-5' }, async ({ request }) => {
    needFailedRun();
    const run = await runConnection(request);
    state.fixedRunId = run.ingestionId;
    state.fixedStatus = run.status;
    save();
    expect(run.status, 'the run over the valid path succeeds').toBe('succeeded');
    expect(run.ingestionId, 'a new run, not the failed one').not.toBe(state.failedRunId);
    const documents = await listAllIngestionDocuments(request, state.tenant, run.ingestionId, 'all');
    expect.soft(processedRefs(documents), 'notes_txt.txt is processed').toEqual([VALID_FILE]);
  });

  test('Step 6 vector_search "LOC-TXT-KEY-3C4D5E" returns notes_txt.txt', { tag: '@step-6' }, async () => {
    skipIfEnvMissing(...MCP_ENV);
    needFixedRun();
    const scopeId = await scope();
    // Qdrant is written just after the run reports succeeded, so poll.
    await expect
      .poll(async () => hitPaths(await searchHits(await mcpClient(), state.tenant, KEYWORD, 20, { source_scope_id: scopeId }), KEYWORD), {
        message: `${KEYWORD} returns notes_txt.txt`,
        timeout: 30_000
      })
      .toEqual([VALID_FILE]);
  });
});
