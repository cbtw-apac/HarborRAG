// HARBORRAG-1371 (E2E-FLOW-LOCAL-02): Local connector -> full ingestion -> incremental run without change -> edit, add and
// delete files -> incremental runs -> force run; retrieval stays correct after every change.
//
// Test case for readers: docs/local/HARBORRAG-1371-e2e-local-incremental.md (step table, data, deviations from the ticket).
//
// One connection over one folder (3 files) is ingested seven times in a row. The steps share one run state and run in
// order; step numbers are the ticket's. A step that needs an earlier run skips itself when that run did not succeed.
// Run: one worker, one run id. A single step run with -g needs the HARBORRAG_E2E_RUN_ID of the run that made the data.
//
// Adaptations to the ticket (listed in the doc): the runs go through the HTTP API (not the CLI), the connection lives in
// the shared tenant and is its own source scope, and the fixtures (fixtures/local/11_incremental) are static.
//
// Environment (names only; values stay in .env): HARBORRAG_E2E_LOCAL_ROOT, HARBORRAG_E2E_LOCAL_ROOT_IN_WORKER,
// TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE, QDRANT_URL, HARBORRAG_MCP_URL, HARBORRAG_E2E_MCP_TOKEN,
// HARBORRAG_E2E_KEEP_DATA (optional). When CI is set, a missing setting fails the run instead of skipping.

import fs from 'node:fs';
import path from 'node:path';
import { test, expect, request as playwrightRequest, type APIRequestContext } from '@playwright/test';
import { listAllIngestionDocuments, processedRefs } from '../../../../../src/api/services/IngestionDocuments';
import { cleanupProject, ensureConnection, ensureProject, getIngestion, pollUntilTerminal, startIngestion } from '../../../../../src/api/services/IngestionRunner';
import { config } from '../../../../../src/config/env';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { graphDataReader } from '../../../../../src/services/falkor/GraphDataReader';
import { hitPaths, qdrantDocs, scopeIdOf } from '../../../../../src/services/local/LocalChecks';
import { loadManifest, LocalSource } from '../../../../../src/services/local/LocalSource';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { listDocuments } from '../../../../../src/services/mcp/McpReaders';
import { searchHits } from '../../../../../src/services/mcp/McpVectorSearch';
import { sleep } from '../../../../../src/utils/sleep';

// ---- Fixture data (ticket HARBORRAG-1371) ----

const KW = loadManifest().incremental;
const BASE_FILES = ['inc_a.md', 'inc_b.txt', 'inc_c.csv'];
const NEW_FILE = 'inc_new_d.md';
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_E2E_MCP_TOKEN'];
const RUN_LIMIT_MS = 5 * 60_000;
// cleanupProject waits up to 300 s for the project to delete; the afterAll hook must outlast that, or the default 30 s kills it.
const CLEANUP_LIMIT_MS = 330_000;

type Counters = { discovered: number; processed: number; skipped: number; failed: number };

type State = {
  runId: string;
  tenant: string;
  project: string;
  connection: string;
  scope?: string;
  graph?: string;
  /** Final status and counters of each ingestion, by the step that made it (step 5 makes two). */
  runs: Record<string, { ingestionId: string; status: string; counters: Counters }>;
  /** chunk ids per file before the force run (step 6). */
  chunksBeforeForce?: Record<string, string[]>;
};

const { state, save } = createRunContext<State>('e2e-local-1371', (runId) => ({
  runId,
  tenant: config.local.sharedTenant,
  project: `e2e-local-f02-${runId}`,
  connection: `f02-inc-${runId}`,
  runs: {}
}));

const source = new LocalSource(state.runId);
const folder = () => path.join(source.runDir, '11_incremental');

// ---- Helpers ----

/** Starts one run, polls it to a terminal status and records it under `key`. */
async function runOnce(request: APIRequestContext, key: string, mode: 'incremental' | 'force' = 'incremental') {
  const started = await startIngestion(request, state.tenant, state.project, state.connection, mode);
  const { current } = await pollUntilTerminal(request, state.tenant, started.ingestion_id, started.status, { limitMs: RUN_LIMIT_MS });
  const detail = await getIngestion(request, state.tenant, started.ingestion_id);
  state.runs[key] = { ingestionId: started.ingestion_id, status: current, counters: detail.counters };
  save();
  expect(current, `${mode} run ${key} must succeed`).toBe('succeeded');
  return state.runs[key];
}

/** The run recorded under `key`, or a skip when the step that makes it did not succeed. */
function needRun(key: string) {
  const run = state.runs[key];
  test.skip(!run || run.status !== 'succeeded', `run ${key} must succeed first`);
  return run;
}

async function graphName(): Promise<string> {
  if (!state.graph) {
    state.graph = requireStored(await graphDataReader.resolveGraphNameForTenant(state.tenant), `no FalkorDB graph for tenant ${state.tenant}`);
    save();
  }
  return state.graph;
}

async function scope(): Promise<string> {
  if (!state.scope) {
    state.scope = await scopeIdOf(await graphName(), `${state.project}/${state.connection}`);
    save();
  }
  return state.scope;
}

/** Chunk ids per file in Qdrant, once the files are exactly `files` (Qdrant is written just after the run reports succeeded). */
async function chunkIdsOf(files: string[]): Promise<Record<string, string[]>> {
  const scopeId = await scope();
  const read = async () => Object.fromEntries(Object.entries(await qdrantDocs(state.tenant, scopeId)).map(([file, chunks]) => [file, chunks.map((c) => String(c.chunk_id))]));
  await expect.poll(async () => Object.keys(await read()).sort(), { message: `Qdrant holds exactly ${files}`, timeout: 30_000 }).toEqual([...files].sort());
  return read();
}

// ---- Spec ----

test.describe('HARBORRAG-1371 Local incremental and force E2E', { tag: ['@HARBORRAG-1371', '@e2e', '@local'] }, () => {
  test.describe.configure({ timeout: 2 * RUN_LIMIT_MS + 60_000 });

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

  /** The files vector_search returns for a keyword in this connection's scope (top_k 20). */
  async function hits(keyword: string): Promise<string[]> {
    return hitPaths(await searchHits(await mcpClient(), state.tenant, keyword, 20, { source_scope_id: await scope() }), keyword);
  }

  /** Chunk ids returned for a keyword (top_k 20); a chunk must not appear twice. */
  async function hitIds(keyword: string): Promise<string[]> {
    return (await searchHits(await mcpClient(), state.tenant, keyword, 20, { source_scope_id: await scope() })).map((hit) => String(hit.id));
  }

  /** Titles of this connection's documents as MCP lists them. */
  async function listedDocuments(): Promise<number> {
    const { documents } = await listDocuments(await mcpClient(), state.tenant);
    const scopeId = await scope();
    return documents.filter((doc) => JSON.stringify(doc).includes(scopeId)).length;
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

  test('Step 1 Full ingestion: the run succeeds and the 3 files are stored as 3 documents', { tag: '@step-1' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    const dir = source.stage('11_incremental/base', '11_incremental');
    expect(fs.readdirSync(dir).sort(), 'the base folder holds the 3 files').toEqual(BASE_FILES);
    await ensureProject(request, state.tenant, state.project, `qa-e2e F02 local ${state.runId}`);
    await ensureConnection(request, state.tenant, state.project, state.connection, source.connectionBody('F02 incremental', dir));

    const run = await runOnce(request, 'step1');
    const documents = await listAllIngestionDocuments(request, state.tenant, run.ingestionId, 'all');
    expect.soft(processedRefs(documents), 'all 3 files are processed').toEqual(BASE_FILES);
    expect.soft(Object.keys(await chunkIdsOf(BASE_FILES)).sort(), 'Qdrant holds the 3 files').toEqual(BASE_FILES);
    expect.soft(await listedDocuments(), 'list_documents shows 3 documents').toBe(3);
  });

  test('Step 2 Incremental run without change: all 3 are skipped, nothing is processed, each chunk is returned once', { tag: '@step-2' }, async ({ request }) => {
    needRun('step1');
    const run = await runOnce(request, 'step2');
    const documents = await listAllIngestionDocuments(request, state.tenant, run.ingestionId, 'all');
    expect.soft(documents.filter((doc) => doc.status === 'skipped').map((doc) => doc.document_ref).sort(), 'all 3 files are skipped').toEqual(BASE_FILES);
    expect.soft(run.counters.processed, 'nothing is processed').toBe(0);
    const ids = await hitIds(KW.a1);
    expect.soft(ids.length, `${KW.a1} is found`).toBeGreaterThan(0);
    expect.soft(new Set(ids).size, `no chunk is returned twice: ${ids}`).toBe(ids.length);
  });

  test('Step 3 Edited file: only inc_a.md is processed again, the new keywords replace the old ones, inc_b.txt is still found', { tag: '@step-3' }, async ({ request }) => {
    needRun('step2');
    await sleep(1_100); // the connector compares file times: make sure the modification time moves
    source.putFixtureFile('11_incremental/changes/inc_a_v2.md', path.join(folder(), 'inc_a.md'));
    const run = await runOnce(request, 'step3');
    expect.soft(processedRefs(await listAllIngestionDocuments(request, state.tenant, run.ingestionId, 'all')), 'only inc_a.md is processed again').toEqual(['inc_a.md']);

    // The old chunks are replaced, not added: poll until the old keyword is gone (retrieval can lag the run for a moment).
    await expect.poll(() => hits(KW.a1), { message: `old keyword ${KW.a1} no longer returns inc_a.md`, timeout: 30_000 }).toEqual([]);
    expect.soft(await hits(KW.a2), 'new keyword returns inc_a.md').toEqual(['inc_a.md']);
    expect.soft(await hits(KW.a2x), 'new call sign returns inc_a.md').toEqual(['inc_a.md']);
    expect.soft(await hits(KW.a1x), 'old call sign is gone').toEqual([]);
    expect.soft(await hits(KW.b), 'unchanged inc_b.txt is still found').toEqual(['inc_b.txt']);
  });

  test('Step 4 New file: only the new file is processed, 4 documents, nothing duplicated', { tag: '@step-4' }, async ({ request }) => {
    needRun('step3');
    source.putFixtureFile(`11_incremental/changes/${NEW_FILE}`, path.join(folder(), NEW_FILE));
    const run = await runOnce(request, 'step4');
    expect.soft(processedRefs(await listAllIngestionDocuments(request, state.tenant, run.ingestionId, 'all')), 'only the new file is processed').toEqual([NEW_FILE]);

    const chunks = await chunkIdsOf([...BASE_FILES, NEW_FILE]);
    const all = Object.values(chunks).flat();
    expect.soft(new Set(all).size, 'no chunk id is stored twice').toBe(all.length);
    expect.soft(await hits(KW.d), 'the new keyword returns the new file').toEqual([NEW_FILE]);
    expect.soft(await listedDocuments(), 'list_documents shows 4 documents').toBe(4);
  });

  test('Step 5 Deleted file: after two complete scans inc_b.txt is gone, its keyword returns nothing, inc_a.md is still found', { tag: '@step-5' }, async ({ request }) => {
    needRun('step4');
    fs.rmSync(path.join(folder(), 'inc_b.txt'));
    // A file is retired after it is missing from 2 complete scans, so run twice. Both runs are plain incremental runs.
    await runOnce(request, 'step5a');
    await runOnce(request, 'step5b');

    const remaining = ['inc_a.md', 'inc_c.csv', NEW_FILE];
    await chunkIdsOf(remaining);
    await expect.poll(() => listedDocuments(), { message: 'list_documents no longer lists inc_b.txt (3 documents)', timeout: 30_000 }).toBe(3);
    expect.soft(await hits(KW.b), 'the deleted file keyword returns nothing').toEqual([]);
    expect.soft(await hits(KW.a2), 'inc_a.md is still found').toEqual(['inc_a.md']);
  });

  test('Step 6 Force run: the same documents are listed, no chunk id appears twice, chunk ids equal those before the force run', { tag: '@step-6' }, async ({ request }) => {
    needRun('step5b');
    const remaining = ['inc_a.md', 'inc_c.csv', NEW_FILE];
    const before = await chunkIdsOf(remaining);
    state.chunksBeforeForce = before;
    save();

    const run = await runOnce(request, 'step6', 'force');
    expect.soft(processedRefs(await listAllIngestionDocuments(request, state.tenant, run.ingestionId, 'all')), 'a force run processes every remaining document').toEqual(remaining);

    const after = await chunkIdsOf(remaining);
    const all = Object.values(after).flat();
    expect.soft(new Set(all).size, 'no chunk id is stored twice after the force run').toBe(all.length);
    const sorted = (chunks: Record<string, string[]>) => Object.fromEntries(Object.entries(chunks).map(([file, ids]) => [file, [...ids].sort()]));
    expect.soft(sorted(after), 'the chunk ids are the same as before the force run').toEqual(sorted(before));
    expect.soft(await listedDocuments(), 'list_documents still shows 3 documents').toBe(3);
    const ids = await hitIds(KW.a2);
    expect.soft(new Set(ids).size, `no chunk is returned twice: ${ids}`).toBe(ids.length);
  });
});
