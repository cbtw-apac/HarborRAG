// HARBORRAG-1690 (step 11 of E2E-FLOW-SP-01, split from HARBORRAG-1358): site pages are ingested only with include_pages on.
//
// Two ingestions of the whole site (no root_path: the connector loads site pages only when no path is set, so the
// site's files are ingested too). Each run can take up to 60 minutes. Run with one worker.
//   1. include_pages false: the page key is not found in the run.
//   2. include_pages true: the page key is found in the run.
// The first test clears the tenant (SHAREPOINT_TENANT_1690, its own tenant, separate from HARBORRAG-1358) before the runs, so the
// data of the last run stays in the tenant for a manual check until the next run.
//
// Environment (names only; values stay in .env): SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID, MICROSOFT_CLIENT_ID (device_code
// sign-in done for the tenant), SHAREPOINT_TEST_SITE_URL (the site, without /SitePages/...), SHAREPOINT_PAGE_KEY (the text
// on the test page, e.g. SP-PAGE-KEY-8E2F4A), HARBORRAG_MCP_URL and HARBORRAG_MCP_READER_KEY (MCP checks),
// SHAREPOINT_TENANT_1690 (optional, default DEFAULT), CI (a missing setting fails the run instead of skipping).

import { test, expect, type APIRequestContext } from '@playwright/test';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { createRunContext } from '../../../../../src/e2e/RunContext';
import {
  SHAREPOINT_TENANT,
  clearTenantProjects,
  expectFoundInRun,
  sharePointEnv,
  startSharePointRun,
  waitForRunStatus,
  type SharePointRun
} from '../../../../../src/e2e/SharePointFlow';
import { openMcpReader } from '../../../../../src/services/mcp/McpReaders';

const CONNECTION_ID = 'sharepoint-main-1358';
/** The pages runs ingest the whole site: allow up to 60 minutes each. */
const PAGES_LIMIT_MS = 60 * 60_000;
const TERMINAL = ['succeeded', 'failed', 'cancelled'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

const env = sharePointEnv();
const siteUrl = process.env.SHAREPOINT_TEST_SITE_URL ?? '';
const pageKey = process.env.SHAREPOINT_PAGE_KEY ?? '';

type PagesScope = 'off' | 'on';
type State = { tenant?: string; runs: Partial<Record<PagesScope, SharePointRun>> };

const { runId, state, save: saveState } = createRunContext<State>('e2e-sharepoint-pages-1358', () => ({ runs: {} }));

/** Ingests the whole test site with include_pages off or on, keeps the run in the state file, returns its status. */
async function ingestPages(request: APIRequestContext, scope: PagesScope): Promise<string> {
  if (!state.tenant) {
    state.tenant = process.env.SHAREPOINT_TENANT_1690?.trim() || SHAREPOINT_TENANT;
    saveState();
  }
  const run = await startSharePointRun(request, {
    connectionId: CONNECTION_ID,
    scope: `pages-${scope}`,
    runId,
    tenant: state.tenant,
    site: siteUrl,
    includePages: scope === 'on'
  });
  const detail = await waitForRunStatus(request, run, TERMINAL, PAGES_LIMIT_MS);
  state.runs[scope] = { ...run, status: detail.status };
  saveState();
  return detail.status;
}

test.describe('HARBORRAG-1690 site pages E2E', { tag: ['@HARBORRAG-1690', '@e2e', '@sharepoint', '@pages'] }, () => {
  test.beforeAll(() => {
    if ((!env.configured || !siteUrl || !pageKey) && process.env.CI) {
      throw new Error('SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID, MICROSOFT_CLIENT_ID, SHAREPOINT_TEST_SITE_URL and SHAREPOINT_PAGE_KEY must be set on CI');
    }
  });

  test.beforeEach(() => {
    test.skip(!env.configured, 'SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID and MICROSOFT_CLIENT_ID must be set in .env');
    test.skip(!siteUrl || !pageKey, 'SHAREPOINT_TEST_SITE_URL and SHAREPOINT_PAGE_KEY must be set in .env');
  });

  // Runs first: clears the tenant, so the runs start from nothing.
  test('Setup: clear the tenant before the runs', { tag: '@setup' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    state.tenant = process.env.SHAREPOINT_TENANT_1690?.trim() || SHAREPOINT_TENANT;
    state.runs = {};
    saveState();
    const cleared = await clearTenantProjects(request, state.tenant);
    console.log(`cleared ${cleared} project(s) of tenant ${state.tenant}`);
    saveState();
  });

  test('Step 11.1 include_pages false: the run ends SUCCESS and the page text is not in the run', { tag: '@step-11-1' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.setTimeout(PAGES_LIMIT_MS + 60_000);
    const status = await ingestPages(request, 'off');
    expect(status, 'the run with include_pages false ends SUCCESS').toBe('succeeded');
    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, state.runs.off!, pageKey, false);
  });

  test('Step 11.2 include_pages true: the page text is found in the run', { tag: '@step-11-2' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(state.runs.off?.status !== 'succeeded', 'step 11.1 must succeed first');
    test.setTimeout(PAGES_LIMIT_MS + 60_000);
    const status = await ingestPages(request, 'on');
    expect(status, 'the run with include_pages true ends SUCCESS').toBe('succeeded');
    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, state.runs.on!, pageKey, true);
  });

});
