// HARBORRAG-1359 (E2E-FLOW-SP-02): SharePoint -> full ingestion -> SUCCESS -> incremental (no change) -> edit, add and
// delete files -> incremental -> force -> retrieval stays correct.
//
// Steps 3, 4 and 5 change files in the SharePoint library (replace inc_a.md, upload inc_new_d.md, delete inc_b.txt).
// This spec cannot edit SharePoint, so those steps skip with that reason; run them by hand and the run-based checks after
// them still apply.
//
// Deviations from the ticket:
//   - The ticket says PENDING; the API statuses are queued, running and succeeded.
//   - The base folder in the test data is 11_incremental/base (inc_a.md, inc_b.txt and inc_c.csv). The connection allows
//     md and txt only (as the ticket's pre-conditions say), so inc_c.csv is not ingested and the run has 2 documents.
//   - Checks are limited to the documents of each run (the tenant is shared with the other flows).
//
// Environment (names only; values stay in .env): SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID, MICROSOFT_CLIENT_ID (device_code
// sign-in done by the tester before the run), HARBORRAG_MCP_URL and HARBORRAG_MCP_READER_KEY (MCP checks),
// SHAREPOINT_TENANT_1358 (the tenant, temporarily the same as HARBORRAG-1358; cleared before the run).

import { test, expect } from '@playwright/test';
import { listAllIngestionDocuments } from '../../../../../src/api/services/IngestionDocuments';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { createRunContext } from '../../../../../src/e2e/RunContext';
import {
  SHAREPOINT_DATA,
  SHAREPOINT_TENANT,
  clearTenantProjects,
  expectFoundInRun,
  runDocuments,
  sharePointEnv,
  startSharePointRun,
  waitForRunStatus,
  type SharePointRun
} from '../../../../../src/e2e/SharePointFlow';
import { openMcpReader } from '../../../../../src/services/mcp/McpReaders';

const CONNECTION_ID = 'sharepoint-main-1359';
const BASE_ROOT = `${SHAREPOINT_DATA}/harborrag-testing-1359/11_incremental/base`;
// The 15 supported types of the SharePoint connector, minus csv (inc_c.csv is left out of this flow).
const ALLOWED = ['html', 'odt', 'doc', 'md', 'markdown', 'txt', 'docx', 'pptx', 'xlsx', 'epub', 'pdf', 'png', 'jpg', 'jpeg'];
const EXPECTED_DOCUMENTS = 2; // inc_a.md and inc_b.txt
const RUN_LIMIT_MS = 15 * 60_000;
const TERMINAL = ['succeeded', 'failed', 'cancelled'];

const KEY_A_V1 = 'LOC-INC-A-KEY-v1';
const KEY_B = 'LOC-INC-B-KEY-v1';

type State = { runs: Partial<Record<'full' | 'incremental' | 'force', SharePointRun>> };
const { runId, state, save } = createRunContext<State>('e2e-sharepoint-1359', () => ({ runs: {} }));

const env = sharePointEnv();
/** Temporary: the tenant of HARBORRAG-1358 (SHAREPOINT_TENANT_1358), cleared before the run. */
const tenantName = (): string => process.env.SHAREPOINT_TENANT_1358?.trim() || SHAREPOINT_TENANT;
/** One project for the three runs: the incremental and force runs only skip what the full run already ingested. */
const flowProject = (): string => `e2e-sp-1359-${runId}`;
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

test.describe('HARBORRAG-1359 SharePoint -> incremental and force E2E', { tag: ['@HARBORRAG-1359', '@e2e', '@sharepoint'] }, () => {
  test.beforeAll(() => {
    if (!env.configured && process.env.CI) throw new Error('SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID and MICROSOFT_CLIENT_ID must be set on CI');
  });

  test.beforeEach(() => {
    test.skip(!env.configured, 'SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID and MICROSOFT_CLIENT_ID must be set in .env');
  });

  // Runs first: clears the tenant, so the runs start from nothing and their data stays for a manual check.
  test('Setup: clear the tenant before the runs', { tag: '@setup' }, async ({ request }) => {
    state.runs = {};
    save();
    const cleared = await clearTenantProjects(request, tenantName());
    console.log(`cleared ${cleared} project(s) of tenant ${tenantName()}`);
    save();
  });

  test('Step 1 Full ingestion ends SUCCESS with 2 documents', { tag: '@step-1' }, async ({ request }) => {
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    const run = await startSharePointRun(request, {
      tenant: tenantName(), project: flowProject(), connectionId: CONNECTION_ID, scope: 'full', runId, rootPath: BASE_ROOT, allowedExtensions: ALLOWED });
    const detail = await waitForRunStatus(request, run, TERMINAL, RUN_LIMIT_MS);
    state.runs.full = { ...run, status: detail.status };
    save();

    expect(detail.status, 'the full run ends SUCCESS').toBe('succeeded');
    expect((await runDocuments(request, run)).length, `${EXPECTED_DOCUMENTS} documents`).toBe(EXPECTED_DOCUMENTS);
  });

  test('Step 2 Incremental with no change: both documents SKIPPED, the chunk is returned once', { tag: '@step-2' }, async ({ request }) => {
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    skipIfEnvMissing(...MCP_ENV);
    test.skip(state.runs.full?.status !== 'succeeded', 'step 1 must succeed first');

    const run = await startSharePointRun(request, {
      tenant: tenantName(), project: flowProject(), connectionId: CONNECTION_ID, scope: 'incremental', runId, rootPath: BASE_ROOT, allowedExtensions: ALLOWED });
    const detail = await waitForRunStatus(request, run, TERMINAL, RUN_LIMIT_MS);
    state.runs.incremental = { ...run, status: detail.status };
    save();

    expect(detail.status, 'the incremental run ends SUCCESS').toBe('succeeded');
    const skipped = await listAllIngestionDocuments(request, run.tenant, run.ingestionId, 'skipped');
    expect(skipped.length, `all ${EXPECTED_DOCUMENTS} documents are SKIPPED`).toBe(EXPECTED_DOCUMENTS);

    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, state.runs.full!, KEY_A_V1, true);
  });

  test('Step 3 Replace inc_a.md with inc_a_v2.md, incremental run: only inc_a.md is processed again', { tag: '@step-3' }, async () => {
    test.skip(true, 'Manual step: replace inc_a.md with inc_a_v2.md in SharePoint (the spec cannot edit SharePoint)');
  });

  test('Step 4 Upload inc_new_d.md, incremental run: 4 documents, nothing duplicated', { tag: '@step-4' }, async () => {
    test.skip(true, 'Manual step: upload inc_new_d.md to SharePoint (the spec cannot edit SharePoint)');
  });

  test('Step 5 Delete inc_b.txt, two incremental runs: inc_b.txt is no longer active', { tag: '@step-5' }, async () => {
    test.skip(true, 'Manual step: delete inc_b.txt in SharePoint (the spec cannot edit SharePoint)');
  });

  test('Step 6 Force reprocess: same documents, no chunk_id twice, content unchanged', { tag: '@step-6' }, async ({ request }) => {
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    skipIfEnvMissing(...MCP_ENV);
    test.skip(state.runs.full?.status !== 'succeeded', 'step 1 must succeed first');

    const run = await startSharePointRun(request, { tenant: tenantName(), project: flowProject(), connectionId: CONNECTION_ID, scope: 'force', runId, rootPath: BASE_ROOT, allowedExtensions: ALLOWED, mode: 'force'
    });
    const detail = await waitForRunStatus(request, run, TERMINAL, RUN_LIMIT_MS);
    state.runs.force = { ...run, status: detail.status };
    save();

    expect(detail.status, 'the force run ends SUCCESS').toBe('succeeded');
    expect((await runDocuments(request, run)).length, `the same ${EXPECTED_DOCUMENTS} documents are listed`).toBe(EXPECTED_DOCUMENTS);

    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, run, KEY_B, true);
    await expectFoundInRun(mcp, request, run, KEY_A_V1, true);
  });
});
