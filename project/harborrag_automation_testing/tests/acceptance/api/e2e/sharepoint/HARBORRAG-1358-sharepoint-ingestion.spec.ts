// HARBORRAG-1358 (E2E-FLOW-SP-01): SharePoint -> ingestion (queued -> running -> succeeded) of every supported file type,
// nested folders and site pages -> retrieval. Unsupported files are skipped.
//
// One tenant per run of this spec, named e2e_sp_f01_<epoch seconds> as in the ticket. Two ingestions: the whole folder
// harborrag-testing-1358 ('root': supported formats, unsupported files and nested folders in one run) and the deep folder
// (its own run, because L0 to L2 must not be found in it). Steps run in order and share one run state file, so run with
// one worker. A step whose earlier step did not succeed is skipped.
//
// Deviations from the ticket:
//   - The ticket says PENDING; the API statuses are queued, running and succeeded (as in HARBORRAG-1352).
//   - Step 3 checks the document count through the API and the payload fields in Qdrant (src/e2e/SharePointStores).
//     The ticket's sharepoint_hashes is the payload's content_hash. The fields the payload does not carry (etag, ctag,
//     size, path, site_name, drive_name, created_by, updated_by, parent, record_id) are not checked.
//   - Step 4 checks the FalkorDB graph of the run's succeeded documents (src/e2e/SharePointStores).
//   - Step 6 checks the source and the document count through MCP; the MCP audit log is not read.
//   - Step 7 is skipped: the tester has no SharePoint permission on 02_filtered_and_hidden and the folder is not in the
//     test data yet, so the visible note and the hidden files cannot be checked.
//   - Step 11 (site pages) is in HARBORRAG-1358-sharepoint-pages.spec.ts.
//
// Environment (names only; values stay in .env): SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID, MICROSOFT_CLIENT_ID (device_code
// sign-in done by the tester before the run), HARBORRAG_MCP_URL and HARBORRAG_MCP_READER_KEY (MCP checks),
// SHAREPOINT_TENANT_1358 (HarborRAG tenant name, optional;
// default DEFAULT), CI (a missing setting fails the run instead of skipping).

import { test, expect, type APIRequestContext } from '@playwright/test';
import { call } from '../../../../../src/api/clients/V2ApiClient';
import { expectMatchesSchema } from '../../../../../src/api/contract/OpenApiContract';
import { getIngestion, settlePair, temporalConsistent, type IngestionDetail } from '../../../../../src/api/services/IngestionRunner';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { createRunContext } from '../../../../../src/e2e/RunContext';
import { qdrantConfigured } from '../../../../../src/e2e/IngestionStores';
import {
  expectSharePointGraph,
  expectSharePointGraphNames,
  expectSharePointPayloads,
  itemIdOf,
  readSharePointGraph,
  readSharePointPoints
} from '../../../../../src/e2e/SharePointStores';
import {
  SHAREPOINT_DATA,
  SHAREPOINT_TENANT,
  clearTenantProjects,
  deleteSharePointProject,
  expectFoundInRun,
  runDocuments,
  sharePointEnv,
  startSharePointRun,
  waitForRunStatus,
  type SharePointRun
} from '../../../../../src/e2e/SharePointFlow';
import { listDocuments, listSources, openMcpReader } from '../../../../../src/services/mcp/McpReaders';
import { describeSourceWorkflow, sourceSkipReasons } from '../../../../../src/services/temporal/TemporalWorkflows';
import { waitForRunObserved } from '../../../../../src/e2e/SharePointFlow';

// ---- Fixture data (ticket HARBORRAG-1358) ----

const CONNECTION_ID = 'sharepoint-main-1358';
const ROOT = `${SHAREPOINT_DATA}/harborrag-testing-1358`;

/** Folder of each scope, relative to the library (root_path of the connection). */
const SCOPE_PATH = {
  root: ROOT,
  deep: `${ROOT}/03_nested/level1/level2/level3`
} as const;

/** One keyword per file type, found in the content of the file (01_supported_formats). */
const FORMAT_KEYWORDS: Record<string, string> = {
  HTML: 'LOC-HTML-KEY-4D5E6F',
  ODT: 'LOC-ODT-KEY-6F7A8B',
  DOC: 'LOC-DOC-KEY-9C0D1E',
  MD: 'LOC-MD-KEY-1A2B3C',
  MARKDOWN: 'LOC-MARKDOWN-KEY-2B3C4D',
  TXT: 'LOC-TXT-KEY-3C4D5E',
  DOCX: 'AUTO-DOCX-KEY-9F2A1C',
  PPTX: 'AUTO-PPTX-KEY-E1F5B9',
  XLSX: 'AUTO-XLSX-KEY-C8D3A6',
  CSV: 'LOC-CSV-KEY-5E6F7A',
  EPUB: 'LOC-EPUB-KEY-8B9C0D',
  PDF: 'AUTO-PDF-KEY-4B7E2D',
  PNG: 'AUTO-PNG-KEY-6A4C2E',
  JPG: 'AUTO-JPG-KEY-3D9F7B',
  JPEG: 'LOC-JPEG-KEY-7A8B9C'
};
const FORMAT_COUNT = 15;

/** Unsupported file in 02_unsupported_files (and one in 03_nested/skipme): it must be skipped, never found. */
const UNSUPPORTED_KEYWORD = 'LOC-YML-KEY-6A5B4C';
/** Skipped files in the whole folder: the .yml in 02_unsupported_files and the .yml in 03_nested/skipme. */
const UNSUPPORTED_COUNT = 2;

/** Nested folders: one keyword per level, plus the draft and the two duplicate names. */
const NESTED_KEYWORDS: Record<string, string> = {
  L0: 'LOC-NEST-L0-KEY-7C1E4A',
  L1: 'LOC-NEST-L1-KEY-3D8B2F',
  L2: 'LOC-NEST-L2-KEY-9A6E5C',
  L3: 'LOC-NEST-L3-KEY-F4B7D1',
  L4: 'LOC-NEST-L4-KEY-2E9C8A',
  draft: 'LOC-DRAFT-KEY-5B3F7E',
  dup_a: 'LOC-DUPA-KEY-8D2A6C',
  dup_b: 'LOC-DUPB-KEY-C7E1B9'
};
/** 03_nested holds 9 files; skipme/ holds one unsupported .yml, so 8 are documents. */
const NESTED_COUNT = 8;
/** The whole folder: the supported formats plus the nested documents. */
const ROOT_COUNT = FORMAT_COUNT + NESTED_COUNT;
/** The deep scope holds 3 documents: l3_file.md, level4/l4_file.md and level4/draft_note.txt. */
const DEEP_COUNT = 3;
/** Step 2 also checks Temporal (the same env as the Jira and Confluence ingestion specs). */
const TEMPORAL_ENV = ['TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE'];
/** File names of the nested folder (03_nested), as the documents carry them in Qdrant. */
const NESTED_FILE_NAMES = ['root_file.md', 'l1_file.md', 'l2_file.txt', 'l3_file.md', 'l4_file.md', 'draft_note.txt', 'report.md'];

const RUN_LIMIT_MS = 15 * 60_000;
const TERMINAL = ['succeeded', 'failed', 'cancelled'];

// ---- Environment and run state ----

const env = sharePointEnv();
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

type ScopeKey = 'root' | 'deep' | 'pages';
type State = { tenant?: string; runs: Partial<Record<ScopeKey, SharePointRun>> };

const { runId, state, save: saveState } = createRunContext<State>('e2e-sharepoint-1358', () => ({ runs: {} }));

/** Runs one ingestion of a scope, keeps its result in the state file, and returns the final API status. */
async function ingestScope(
  request: APIRequestContext,
  scope: ScopeKey,
  options: { rootPath?: string; site?: string; includePages?: boolean },
  limitMs: number = RUN_LIMIT_MS
): Promise<string> {
  // The HarborRAG tenant of this spec comes from SHAREPOINT_TENANT_1358 (set in .env), else DEFAULT. Its device-code
  // sign-in must be done for that same name: `dev.sh sharepoint-login --tenant <name>`.
  if (!state.tenant) {
    state.tenant = process.env.SHAREPOINT_TENANT_1358?.trim() || SHAREPOINT_TENANT;
    saveState();
  }
  const run = await startSharePointRun(request, { connectionId: CONNECTION_ID, scope, runId, tenant: state.tenant, ...options });
  const detail = await waitForRunStatus(request, run, TERMINAL, limitMs);
  state.runs[scope] = { ...run, status: detail.status };
  saveState();
  return detail.status;
}

const runOf = (scope: ScopeKey): SharePointRun | undefined => state.runs[scope];

// ---- Tests ----

test.describe('HARBORRAG-1358 SharePoint -> ingestion E2E', { tag: ['@HARBORRAG-1358', '@e2e', '@sharepoint'] }, () => {
  // On CI a missing SharePoint setting fails the run; locally the tests skip, so a dev machine without .env stays usable.
  test.beforeAll(() => {
    if (!env.configured && process.env.CI) {
      throw new Error('SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID and MICROSOFT_CLIENT_ID must be set on CI');
    }
  });

  test.beforeEach(() => {
    test.skip(!env.configured, 'SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID and MICROSOFT_CLIENT_ID must be set in .env');
  });

  // Runs first: clears the tenant, so the run starts from nothing and its data stays for a manual check afterwards.
  test('Setup: clear the tenant before the run', { tag: '@setup' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    state.tenant = process.env.SHAREPOINT_TENANT_1358?.trim() || SHAREPOINT_TENANT;
    state.runs = {};
    saveState();
    const cleared = await clearTenantProjects(request, state.tenant);
    console.log(`cleared ${cleared} project(s) of tenant ${state.tenant}`);
    saveState();
  });

  test('Step 1 Config loads and every service is healthy', { tag: '@step-1' }, async ({ request }) => {
    const live = await call(request, 'GET', '/healthz', { caller: 'none' });
    expect(live.status()).toBe(200);

    const ready = await call(request, 'GET', '/readyz', { caller: 'none' });
    const body = (await ready.json()) as { status: string; checks: Record<string, string> };
    await expectMatchesSchema(body, 'Readiness');
    expect(ready.status(), `readyz checks ${JSON.stringify(body.checks)}`).toBe(200);
    expect(Object.values(body.checks).every((value) => value === 'ok')).toBe(true);
  });

  test('Step 2 Ingestion of harborrag-testing-1358 goes queued -> running -> succeeded, matching Temporal', { tag: '@step-2' }, async ({ request }) => {
    skipIfEnvMissing(...TEMPORAL_ENV);
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    // Start the run, then poll the API and Temporal together (one pair per read).
    const started = await startSharePointRun(request, {
      connectionId: CONNECTION_ID,
      scope: 'root',
      runId,
      tenant: (state.tenant ||= process.env.SHAREPOINT_TENANT_1358?.trim() || SHAREPOINT_TENANT),
      rootPath: SCOPE_PATH.root
    });
    saveState();
    const { detail, statusSeen, observed } = await waitForRunObserved(request, started, TERMINAL, RUN_LIMIT_MS, 2_000, started.status);
    state.runs.root = { ...started, status: detail.status };
    saveState();
    expect(detail.status, 'the run ends SUCCESS').toBe('succeeded');
    // API path: queued --> running --> succeeded, in this order.
    expect(statusSeen, 'API status path').toEqual(['queued', 'running', 'succeeded']);
    // Temporal agrees with every observed API status (queued may show no workflow yet).
    for (const pair of observed) {
      if (temporalConsistent(pair.api, pair.temporal)) continue;
      const acceptable = await settlePair(request, started.tenant, started.ingestionId, pair);
      expect(acceptable, `Temporal ${pair.temporal} while the API status is ${pair.api} never settled`).toBe(true);
    }
    // Temporal agrees with the API at the end: the source workflow of this run is COMPLETED, and it is the workflow the API names.
    const run = started;
    const workflow = await describeSourceWorkflow(request, run.ingestionId);
    expect(workflow?.status, 'Temporal status of the source workflow').toBe('WORKFLOW_EXECUTION_STATUS_COMPLETED');
    expect(workflow?.workflowId, 'Temporal workflow ID equals the workflow_id the API returns').toBe(detail.workflow_id);
    expect(workflow?.runId, 'Temporal reports an execution run ID').toBeTruthy();
  });

  test('Step 3 Documents: 15 supported formats and 8 nested documents, all SUCCESS; Qdrant payload of every chunk', { tag: '@step-3' }, async ({ request }) => {
    test.skip(runOf('root')?.status !== 'succeeded', 'step 2 must succeed first');
    const run = runOf('root')!;
    const documents = await runDocuments(request, run);
    expect(documents.length, `${ROOT_COUNT} documents: ${FORMAT_COUNT} formats and ${NESTED_COUNT} nested`).toBe(ROOT_COUNT);
    expect(
      documents.filter((doc) => doc.status !== 'succeeded').map((doc) => doc.document_ref),
      'every document is SUCCESS'
    ).toEqual([]);

    if (qdrantConfigured()) {
      const succeeded = documents.filter((doc) => doc.status === 'succeeded').map((doc) => doc.document_id);
      expectSharePointPayloads(await readSharePointPoints(run.tenant, succeeded), succeeded, 'step 3');
    }
  });

  test('Step 4 FalkorDB: one file node per succeeded document; chunk nodes equal the Qdrant points', { tag: '@step-4' }, async ({ request }) => {
    test.skip(runOf('root')?.status !== 'succeeded', 'step 2 must succeed first');
    const run = runOf('root')!;
    // Documents that failed in the run (for example a file the parser rejected) have no graph node: only the succeeded ones.
    const succeeded = (await runDocuments(request, run)).filter((doc) => doc.status === 'succeeded');
    const itemIds = succeeded.map((doc) => itemIdOf(doc.document_ref));
    const points = qdrantConfigured() ? await readSharePointPoints(run.tenant, succeeded.map((doc) => doc.document_id)) : [];
    const graph = await readSharePointGraph(run.tenant);
    expectSharePointGraph(graph, itemIds, qdrantConfigured() ? points.length : undefined, 'step 4');
    if (qdrantConfigured()) expectSharePointGraphNames(graph, points, 'step 4');
  });

  test('Step 5 vector_search finds each supported file type by its keyword', { tag: '@step-5' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(runOf('root')?.status !== 'succeeded', 'step 2 must succeed first');
    const mcp = await openMcpReader(request);
    for (const keyword of Object.values(FORMAT_KEYWORDS)) {
      await expectFoundInRun(mcp, request, runOf('root')!, keyword, true);
    }
  });

  test('Step 6 list_sources and list_documents: a SharePoint source; list_documents shows the SUCCESS documents of the run, each with chunks', { tag: '@step-6' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(runOf('root')?.status !== 'succeeded', 'step 2 must succeed first');
    const run = runOf('root')!;
    const mcp = await openMcpReader(request);

    const sources = await listSources(mcp, run.tenant);
    expect(sources.complete).toBe(true);
    const sharePointSources = sources.sources.filter((source) => source.connector_type === 'sharepoint');
    expect(sharePointSources.length, 'a SharePoint source is listed').toBeGreaterThan(0);
    // Active documents are the ones ingested successfully: the CSV file the parser rejects is not active.
    const runDocs = await runDocuments(request, run);
    const succeededCount = runDocs.filter((doc) => doc.status === 'succeeded').length;
    expect(
      sharePointSources.map((source) => source.active_document_count),
      `the SharePoint source holds ${succeededCount} active documents (the SUCCESS documents of the run)`
    ).toContain(succeededCount);

    // The tenant is shared: count the listed documents that belong to this run.
    const runIds = new Set(runDocs.map((doc) => doc.document_id));
    const listed = await listDocuments(mcp, run.tenant);
    expect(listed.complete).toBe(true);
    const ofRun = listed.documents.filter((doc) => runIds.has(doc.document_id));
    expect(ofRun.length, `list_documents shows the ${succeededCount} SUCCESS documents of the run`).toBe(succeededCount);
    expect(
      ofRun.filter((doc) => doc.connector_type !== 'sharepoint' || doc.chunk_count < 1).length,
      'every document of the run is sharepoint with at least one chunk'
    ).toBe(0);
  });

  test('Step 7 Filtered folder: visible note is found, unsupported and hidden files are skipped', { tag: '@step-7' }, async () => {
    test.skip(true, 'The tester has no SharePoint permission on 02_filtered_and_hidden and the folder has no test data yet; skipped until both are in place');
  });

  test('Step 8 Unsupported files are skipped: the run counts them as skipped and none is found', { tag: '@step-8' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(runOf('root')?.status !== 'succeeded', 'step 2 must succeed first');
    const run = runOf('root')!;
    const detail: IngestionDetail = await getIngestion(request, run.tenant, run.ingestionId);
    expect(detail.counters.skipped, `the ${UNSUPPORTED_COUNT} unsupported .yml files are skipped`).toBeGreaterThanOrEqual(UNSUPPORTED_COUNT);
    // The skip reason is in the workflow result (Temporal), not in the API: the two .yml files are UNSUPPORTED_EXTENSION.
    const reasons = await sourceSkipReasons(request, run.ingestionId);
    expect(reasons?.UNSUPPORTED_EXTENSION, `skipped_by_reason UNSUPPORTED_EXTENSION = the ${UNSUPPORTED_COUNT} .yml files`).toBe(UNSUPPORTED_COUNT);
    // No document row for the skipped files: the run keeps exactly the supported documents (step 3 counts them too).
    const documents = await runDocuments(request, run);
    expect(documents.length, 'no document row for the skipped .yml files').toBe(ROOT_COUNT);
    // The unsupported file's keyword is not searchable.
    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, run, UNSUPPORTED_KEYWORD, false);
  });

  test('Step 9 Nested folders: 8 nested documents from 4 levels, each keyword found', { tag: '@step-9' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(runOf('root')?.status !== 'succeeded', 'step 2 must succeed first');
    const mcp = await openMcpReader(request);
    for (const keyword of Object.values(NESTED_KEYWORDS)) {
      await expectFoundInRun(mcp, request, runOf('root')!, keyword, true);
    }
    // Eight nested documents, two of them named report.md (dup_a and dup_b are separate documents).
    if (qdrantConfigured()) {
      const run = runOf('root')!;
      const succeeded = (await runDocuments(request, run)).filter((doc) => doc.status === 'succeeded').map((doc) => doc.document_id);
      const titles = new Map<string, string>();
      for (const point of await readSharePointPoints(run.tenant, succeeded)) {
        const payload = point.payload ?? {};
        const documentId = String(payload.document_id ?? '');
        if (documentId && !titles.has(documentId)) titles.set(documentId, String(payload.document_title ?? ''));
      }
      const nested = [...titles.entries()].filter(([, title]) => NESTED_FILE_NAMES.includes(title));
      expect(nested.length, `${NESTED_COUNT} nested documents of the run`).toBe(NESTED_COUNT);
      expect(nested.filter(([, title]) => title === 'report.md').length, 'dup_a and dup_b are two report.md documents').toBe(2);
    }
  });

  test('Step 10 Deep folder: L3 and L4 are found, L0 to L2 are not', { tag: '@step-10' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    // Includes the root project delete (up to 10 minutes of waiting) and the deep ingestion (up to 15 minutes).
    test.setTimeout(2 * RUN_LIMIT_MS + 60_000);
    // The root run is no longer needed (step 9 is its last check). Delete its project before the deep run, so the L3 file
    // has one copy in the tenant. The delete is accepted in the background: wait until the project is gone.
    const root = runOf('root');
    if (root) {
      const deleted = await deleteSharePointProject(request, root.tenant, root.project);
      expect(deleted, `delete the root run project ${root.project}`).toBeLessThan(300);
      for (let i = 0; i < 120; i++) {
        const listed = await call(request, 'GET', '/v1/admin/projects', { caller: 'admin', headers: { 'X-Tenant-Id': root.tenant } });
        const items = ((await listed.json()) as { items: { project_id: string }[] }).items;
        if (!items.some((item) => item.project_id === root.project)) break;
        await new Promise((resolve) => setTimeout(resolve, 5_000));
      }
      delete state.runs.root;
      saveState();
    }
    const status = await ingestScope(request, 'deep', { rootPath: SCOPE_PATH.deep });
    expect(status, 'the run ends SUCCESS').toBe('succeeded');

    const run = runOf('deep')!;
    expect((await runDocuments(request, run)).length, `${DEEP_COUNT} documents`).toBe(DEEP_COUNT);

    const mcp = await openMcpReader(request);
    for (const level of ['L0', 'L1', 'L2']) await expectFoundInRun(mcp, request, run, NESTED_KEYWORDS[level], false);
    for (const level of ['L3', 'L4']) await expectFoundInRun(mcp, request, run, NESTED_KEYWORDS[level], true);
  });

});
