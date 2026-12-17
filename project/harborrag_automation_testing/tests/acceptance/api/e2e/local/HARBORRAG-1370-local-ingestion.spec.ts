// HARBORRAG-1370 (E2E-FLOW-LOCAL-01): Local connector -> ingestion of every supported file type (queued -> running ->
// succeeded) -> the same folder through a second connection -> nested folders -> a deep sub folder -> retrieval.
//
// Test case for readers: docs/local/HARBORRAG-1370-e2e-local-ingestion.md (step table, data, deviations from the ticket).
//
// Steps run in order and share one run state (one project per run, four connections). Step numbers are the ticket's.
// Step 1 stages the fixtures and creates the project and the connections; steps 2-9 each read the run that step 2 (or 7,
// 8, 9) started through the state file, so a single step run with -g needs the same HARBORRAG_E2E_RUN_ID as the run
// that created it (otherwise it skips).
//
// Adaptations to the ticket (all listed in the doc):
//   - the "CLI" run and the "API" run are both HTTP API runs over two connections of the same folder;
//   - every connection lives in the shared tenant (HARBORRAG_E2E_SHARED_TENANT, default e2e_shared) and is its own
//     source scope; retrieval filters by that scope;
//   - the fixtures (fixtures/local) are static, with the keywords the ticket names.
//
// Environment (names only; values stay in .env):
//   HARBORRAG_E2E_LOCAL_ROOT, HARBORRAG_E2E_LOCAL_ROOT_IN_WORKER   host folder and its path inside the containers (required)
//   TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE                  Temporal state of each run (required)
//   QDRANT_URL                                                     steps 3, 4, 7, 8 skip without it
//   HARBORRAG_MCP_URL, HARBORRAG_E2E_MCP_TOKEN                     steps 5-9 skip without them (token that reads the shared tenant)
//   HARBORRAG_E2E_KEEP_DATA                                        keep the project and the copied files after the run
//   CI                                                             when set, a missing setting fails the run instead of skipping

import fs from 'node:fs';
import path from 'node:path';
import { test, expect, request as playwrightRequest, type APIRequestContext } from '@playwright/test';
import { expectMatchesSchema } from '../../../../../src/api/contract/OpenApiContract';
import { listAllIngestionDocuments, processedRefs } from '../../../../../src/api/services/IngestionDocuments';
import {
  cleanupProject,
  ensureConnection,
  ensureProject,
  getIngestion,
  pollUntilTerminal,
  settlePair,
  startIngestion,
  temporalConsistent
} from '../../../../../src/api/services/IngestionRunner';
import { config } from '../../../../../src/config/env';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { graphDataReader } from '../../../../../src/services/falkor/GraphDataReader';
import { graphFiles, graphReachableFiles, hitPaths, qdrantDocs, scopeIdOf } from '../../../../../src/services/local/LocalChecks';
import { loadManifest, LocalSource, SUPPORTED_EXTENSIONS } from '../../../../../src/services/local/LocalSource';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { listDocuments, listSources } from '../../../../../src/services/mcp/McpReaders';
import { searchHits } from '../../../../../src/services/mcp/McpVectorSearch';

// ---- Fixture data (ticket HARBORRAG-1370) ----

const MANIFEST = loadManifest();
const FORMAT_FILES = Object.keys(MANIFEST.formats).sort();
const NESTED_FILES = Object.keys(MANIFEST.nested).sort();
const API_QUERY = MANIFEST.formats['notes_txt.txt']; // "LOC-TXT-KEY-3C4D5E", the keyword step 7 compares
const DEEP_EXPECTED = ['l3_file.md', 'level4/draft_note.txt', 'level4/l4_file.md'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_E2E_MCP_TOKEN'];
const RUN_LIMIT_MS = 5 * 60_000;
// cleanupProject waits up to 300 s for the project to delete; the afterAll hook must outlast that, or the default 30 s kills it.
const CLEANUP_LIMIT_MS = 330_000;

type Variant = 'fmt' | 'api' | 'nest' | 'deep';

type VariantRun = {
  connectionId: string;
  ingestionId?: string;
  startStatus?: string;
  /** Distinct API statuses seen while polling, in order. */
  history?: string[];
  finalStatus?: string;
  /** source_scope_id of the connection, read once from the graph. */
  scope?: string;
};

type State = {
  runId: string;
  tenant: string;
  project: string;
  graph?: string;
  runs: Record<Variant, VariantRun>;
};

const { state, save } = createRunContext<State>('e2e-local-1370', (runId) => ({
  runId,
  tenant: config.local.sharedTenant,
  project: `e2e-local-f01-${runId}`,
  runs: {
    fmt: { connectionId: `f01-fmt-${runId}` },
    api: { connectionId: `f01-api-${runId}` },
    nest: { connectionId: `f01-nest-${runId}` },
    deep: { connectionId: `f01-deep-${runId}` }
  }
}));
const saveState = save;

const source = new LocalSource(state.runId);
const formatsDir = () => path.join(source.runDir, '01_supported_formats');

// ---- Helpers ----

/** Starts a run of one variant, polls it to a terminal status, records ids and statuses in the state. */
async function runVariant(request: APIRequestContext, variant: Variant, mode: 'incremental' | 'force' = 'incremental') {
  const entry = state.runs[variant];
  const started = await startIngestion(request, state.tenant, state.project, entry.connectionId, mode);
  entry.ingestionId = started.ingestion_id;
  entry.startStatus = started.status;
  saveState();

  const history: string[] = [started.status];
  const { observed, final, current } = await pollUntilTerminal(request, state.tenant, started.ingestion_id, started.status, {
    limitMs: RUN_LIMIT_MS,
    onNewStatus: (status) => history.push(status)
  });
  entry.history = history;
  entry.finalStatus = current;
  saveState();
  return { observed, final, ingestionId: started.ingestion_id };
}

/** The run of a variant, or a skip when the step that makes it did not succeed. */
function succeededRun(variant: Variant): VariantRun & { ingestionId: string } {
  const entry = state.runs[variant];
  test.skip(!entry.ingestionId || entry.finalStatus !== 'succeeded', `the ${variant} run must succeed first`);
  return entry as VariantRun & { ingestionId: string };
}

/** source_scope_id of a variant (read once from the graph, then kept in the state). */
async function scopeOf(variant: Variant): Promise<string> {
  const entry = state.runs[variant];
  if (entry.scope) return entry.scope;
  const graph = requireStored(await graphDataReader.resolveGraphNameForTenant(state.tenant), `no FalkorDB graph for tenant ${state.tenant}`);
  state.graph = graph;
  entry.scope = await scopeIdOf(graph, `${state.project}/${entry.connectionId}`);
  saveState();
  return entry.scope;
}

/** Fails a step that needs a graph: the tenant's graph name, resolved once. */
async function graphName(): Promise<string> {
  if (!state.graph) {
    state.graph = requireStored(await graphDataReader.resolveGraphNameForTenant(state.tenant), `no FalkorDB graph for tenant ${state.tenant}`);
    saveState();
  }
  return state.graph;
}

/** Keywords of `files` that vector_search does not return for their own file (empty when all are found). */
async function missingKeywords(mcp: McpClient, scope: string, keywords: Record<string, string>): Promise<Record<string, string[]>> {
  const misses: Record<string, string[]> = {};
  for (const [file, keyword] of Object.entries(keywords)) {
    const hits = await searchHits(mcp, state.tenant, keyword, 5, { source_scope_id: scope });
    const paths = hitPaths(hits, keyword);
    if (!paths.includes(file)) misses[file] = paths;
  }
  return misses;
}

// ---- Spec ----

test.describe('HARBORRAG-1370 Local ingestion E2E', { tag: ['@HARBORRAG-1370', '@e2e', '@local'] }, () => {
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

  test('Step 1 Setup: 15 fixture files are staged, the project and the four connections are accepted', { tag: '@step-1' }, async ({ request }) => {
    expect(FORMAT_FILES, 'the manifest holds one file per supported type').toHaveLength(15);
    expect(NESTED_FILES, 'the nested set holds 9 files').toHaveLength(9);

    const formats = source.stage('01_supported_formats');
    const nested = source.stage('03_nested');
    for (const file of [...FORMAT_FILES, ...Object.keys(MANIFEST.unsupported)]) {
      expect(fs.existsSync(path.join(formats, file)), `${file} staged`).toBe(true);
    }

    await ensureProject(request, state.tenant, state.project, `qa-e2e F01 local ${state.runId}`);
    // "config loads with no validation error" = every connection upsert answers 200/201 (ensureConnection throws otherwise).
    await ensureConnection(request, state.tenant, state.project, state.runs.fmt.connectionId, source.connectionBody('F01 formats', formats, { allowed_extensions: SUPPORTED_EXTENSIONS }));
    await ensureConnection(request, state.tenant, state.project, state.runs.api.connectionId, source.connectionBody('F01 formats (API)', formats, { allowed_extensions: SUPPORTED_EXTENSIONS }));
    await ensureConnection(request, state.tenant, state.project, state.runs.nest.connectionId, source.connectionBody('F01 nested', nested));
    await ensureConnection(request, state.tenant, state.project, state.runs.deep.connectionId, source.connectionBody('F01 deep', path.join(nested, MANIFEST.deepSubpath)));
  });

  test('Step 2 Ingestion goes queued -> running -> succeeded, matching Temporal, with no failed item', { tag: '@step-2' }, async ({ request }) => {
    const { observed, ingestionId } = await runVariant(request, 'fmt');
    const entry = state.runs.fmt;

    expect(entry.startStatus, 'the run starts queued').toBe('queued');
    expect(entry.history?.at(-1), `status history ${entry.history}`).toBe('succeeded');
    expect(entry.history?.every((status) => ['queued', 'running', 'succeeded'].includes(status)), `only queued, running and succeeded are seen: ${entry.history}`).toBe(true);

    const detail = await getIngestion(request, state.tenant, ingestionId);
    await expectMatchesSchema(detail, 'IngestionOut');
    expect.soft(detail.counters.failed, 'no failed item').toBe(0);
    expect.soft((detail as unknown as { error_category: unknown }).error_category, 'no error category').toBeNull();

    // A pair of API and Temporal status that does not fit is re-read for up to 30 s (Temporal may lag the API).
    for (const pair of observed.filter((p) => !temporalConsistent(p.api, p.temporal))) {
      expect(await settlePair(request, state.tenant, ingestionId, pair), `Temporal ${pair.temporal} while the API status is ${pair.api} never settled`).toBe(true);
    }
  });

  test('Step 3 Documents: the 15 supported files succeed, the unsupported file is not a document', { tag: '@step-3' }, async ({ request }) => {
    const run = succeededRun('fmt');
    const documents = await listAllIngestionDocuments(request, state.tenant, run.ingestionId);
    expect.soft(processedRefs(documents), 'every supported file is a succeeded document').toEqual(FORMAT_FILES);
    expect.soft(processedRefs(documents), 'the unsupported file is not ingested').not.toContain('notes_yml.yml');
    const detail = await getIngestion(request, state.tenant, run.ingestionId);
    expect.soft(detail.counters.processed, 'processed = 15').toBe(15);
  });

  test('Step 3 Qdrant metadata: connector_type local, title, content_hash and last_modified match the file on disk', { tag: '@step-3' }, async () => {
    skipIfEnvMissing('QDRANT_URL');
    succeededRun('fmt');
    const scope = await scopeOf('fmt');
    // Qdrant and the graph are written just after the run reports succeeded, so wait until the 15 files are there.
    await expect.poll(async () => Object.keys(await qdrantDocs(state.tenant, scope)).sort(), { message: 'Qdrant holds exactly the 15 files', timeout: 30_000 }).toEqual(FORMAT_FILES);
    const docs = await qdrantDocs(state.tenant, scope);

    const problems: string[] = [];
    for (const [file, chunks] of Object.entries(docs)) {
      const mtime = fs.statSync(path.join(formatsDir(), file)).mtimeMs;
      for (const chunk of chunks) {
        if (chunk.connector_type !== 'local' || chunk.document_kind !== 'local_file') problems.push(`${file}: connector_type/document_kind ${chunk.connector_type}/${chunk.document_kind}`);
        if (!chunk.content_hash) problems.push(`${file}: empty content_hash`);
        if (!chunk.document_title) problems.push(`${file}: empty document_title`);
        // The chunk payload names the file's modification time last_modified (the ticket says updated_at).
        const modified = Date.parse(String(chunk.last_modified));
        if (!Number.isFinite(modified) || Math.abs(modified - mtime) > 2_000) problems.push(`${file}: last_modified ${chunk.last_modified} != file mtime ${new Date(mtime).toISOString()}`);
      }
      if (new Set(chunks.map((c) => c.document_id)).size !== 1) problems.push(`${file}: chunks span several document_ids`);
    }
    expect(problems, problems.join('\n')).toEqual([]);
  });

  test('Step 3 Qdrant file attributes: name, size, parent_relative_path, created_at and accessed_at equal the file (known gap)', { tag: ['@step-3', '@known-gap'] }, async () => {
    // The ticket lists these fields; dev/v2.0.0 stores no name, size, parent_relative_path or accessed_at in the chunk
    // payload, and its created_at is the ingestion time, not the file's creation time (E2E-LOCAL-01 regression note). The test is expected to fail. When the product stores them it passes, and Playwright then
    // reports "expected to fail": remove test.fail() and update the doc.
    test.fail(true, 'name, size, parent_relative_path and accessed_at are not in the chunk payload, and created_at is the ingestion time, on dev/v2.0.0');
    skipIfEnvMissing('QDRANT_URL');
    succeededRun('fmt');
    const docs = await qdrantDocs(state.tenant, await scopeOf('fmt'));
    const problems: string[] = [];
    for (const [file, chunks] of Object.entries(docs)) {
      const stat = fs.statSync(path.join(formatsDir(), file));
      const want = { name: file, size: stat.size, parent_relative_path: '.', created_at: stat.birthtime.toISOString() };
      const got = chunks[0];
      const createdMatches = Math.abs(Date.parse(String(got.created_at)) - stat.birthtimeMs) <= 2_000;
      if (got.name !== want.name || got.size !== want.size || got.parent_relative_path === undefined || !got.accessed_at || !createdMatches) problems.push(`${file}: want ${JSON.stringify(want)} + accessed_at`);
    }
    expect(problems, problems.join('\n')).toEqual([]);
  });

  test('Step 4 Graph: the 15 documents and their structure are in FalkorDB, consistent with Qdrant', { tag: '@step-4' }, async () => {
    skipIfEnvMissing('QDRANT_URL');
    succeededRun('fmt');
    const scope = await scopeOf('fmt');
    const graph = await graphName();
    await expect.poll(async () => Object.keys(await graphFiles(graph, scope)).length, { message: 'the graph holds the 15 files', timeout: 30_000 }).toBe(15);
    const files = await graphFiles(graph, scope);
    const vectors = await qdrantDocs(state.tenant, scope);

    expect.soft(Object.keys(files).sort(), 'graph files = Qdrant files').toEqual(Object.keys(vectors).sort());
    const mismatched = Object.entries(files).filter(([file, node]) => node.documentId !== vectors[file]?.[0]?.document_id);
    expect.soft(mismatched, 'every graph document id equals the Qdrant document id').toEqual([]);
    expect.soft(Object.entries(files).filter(([, node]) => node.chunks === 0).map(([file]) => file), 'every file has chunks in the graph').toEqual([]);
    await expect.poll(() => graphReachableFiles(graph, scope), { message: 'every file is reached from the DataSource', timeout: 30_000 }).toEqual(FORMAT_FILES);
  });

  test('Step 5 Retrieval: vector_search returns every file for its keyword, including text in PNG, JPG, JPEG, DOC and EPUB', { tag: '@step-5' }, async () => {
    skipIfEnvMissing(...MCP_ENV);
    succeededRun('fmt');
    const misses = await missingKeywords(await mcpClient(), await scopeOf('fmt'), Object.fromEntries(Object.entries(MANIFEST.formats).map(([file, kw]) => [file, kw])));
    expect(misses, `keyword not returned for its file (file: paths returned): ${JSON.stringify(misses)}`).toEqual({});
  });

  test('Step 6 list_sources and list_documents: one local source with freshness, exactly 15 documents', { tag: '@step-6' }, async () => {
    skipIfEnvMissing(...MCP_ENV);
    succeededRun('fmt');
    const scope = await scopeOf('fmt');
    const client = await mcpClient();

    const { sources } = await listSources(client, state.tenant);
    const mine = sources.filter((s) => JSON.stringify(s).includes(scope));
    expect.soft(mine, 'one source for this connection').toHaveLength(1);
    expect.soft(mine[0]?.connector_type, 'the source is local').toBe('local');
    expect.soft(mine[0]?.last_successful_ingestion_at, 'the source reports freshness').toBeTruthy();

    const { documents } = await listDocuments(client, state.tenant);
    const own = documents.filter((d) => JSON.stringify(d).includes(scope));
    expect.soft(own, 'exactly 15 documents').toHaveLength(15);
    expect.soft([...new Set(own.map((d) => d.connector_type))], 'every document is local').toEqual(['local']);
  });

  test('Step 7 Second connection over the same folder: same state flow, same documents, same retrieval result', { tag: '@step-7' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    succeededRun('fmt');
    const { ingestionId } = await runVariant(request, 'api');
    const api = state.runs.api;
    expect(api.history?.at(-1), `status history ${api.history}`).toBe('succeeded');
    expect(api.history, 'same state flow as the first run').toEqual(state.runs.fmt.history);

    const [fmtScope, apiScope] = [await scopeOf('fmt'), await scopeOf('api')];
    expect(apiScope, 'each connection is its own scope').not.toBe(fmtScope);
    const [a, b] = await Promise.all([listAllIngestionDocuments(request, state.tenant, state.runs.fmt.ingestionId!), listAllIngestionDocuments(request, state.tenant, ingestionId)]);
    expect.soft(processedRefs(b), 'both connections list the same documents').toEqual(processedRefs(a));
    expect.soft(Object.keys(await qdrantDocs(state.tenant, apiScope)).sort(), 'Qdrant holds the same files for both').toEqual(Object.keys(await qdrantDocs(state.tenant, fmtScope)).sort());

    const client = await mcpClient();
    const [first, second] = await Promise.all([fmtScope, apiScope].map((scope) => searchHits(client, state.tenant, API_QUERY, 5, { source_scope_id: scope })));
    expect.soft(String(second[0]?.text), `${API_QUERY} returns the same top chunk in both`).toBe(String(first[0]?.text));
  });

  test('Step 8 Nested folders: 9 documents from all 4 levels, both report.md are separate, every keyword returns its own file', { tag: '@step-8' }, async ({ request }) => {
    skipIfEnvMissing('QDRANT_URL', ...MCP_ENV);
    await runVariant(request, 'nest');
    const nest = succeededRun('nest');
    expect(nest.history?.at(-1)).toBe('succeeded');

    const documents = await listAllIngestionDocuments(request, state.tenant, nest.ingestionId);
    expect.soft(processedRefs(documents), '9 documents, skipme/skip_file.md included').toEqual(NESTED_FILES);

    const scope = await scopeOf('nest');
    const docs = await qdrantDocs(state.tenant, scope);
    expect.soft(Object.keys(docs).sort()).toEqual(NESTED_FILES);
    expect.soft(docs['dup_a/report.md']?.[0]?.document_id, 'the two report.md are separate documents').not.toBe(docs['dup_b/report.md']?.[0]?.document_id);

    const misses = await missingKeywords(await mcpClient(), scope, MANIFEST.nested);
    expect.soft(misses, `keyword not returned for its file: ${JSON.stringify(misses)}`).toEqual({});
  });

  test('Step 9 Deep sub folder: only level3 and below are ingested; L0-L2 are not found, L3 and L4 are', { tag: '@step-9' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    await runVariant(request, 'deep');
    const deep = succeededRun('deep');

    const documents = await listAllIngestionDocuments(request, state.tenant, deep.ingestionId);
    expect.soft(processedRefs(documents), '3 documents').toEqual(DEEP_EXPECTED);

    const scope = await scopeOf('deep');
    const client = await mcpClient();
    const found: Record<string, boolean> = {};
    for (const level of ['L0', 'L1', 'L2', 'L3', 'L4']) {
      const keyword = Object.values(MANIFEST.nested).find((kw) => kw.includes(`-NEST-${level}-`))!;
      found[level] = hitPaths(await searchHits(client, state.tenant, keyword, 5, { source_scope_id: scope }), keyword).length > 0;
    }
    expect.soft(found).toEqual({ L0: false, L1: false, L2: false, L3: true, L4: true });
  });
});
