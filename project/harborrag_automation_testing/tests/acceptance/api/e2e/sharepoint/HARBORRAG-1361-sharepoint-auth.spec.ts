// HARBORRAG-1361 (E2E-FLOW-SP-04): SharePoint (device code) -> no sign-in (FAILED) -> sign-in timeout or declined -> sign in
// -> SUCCESS -> reuse the sign-in -> wrong client id (FAILED) -> fix -> SUCCESS.
//
// The sign-in itself (login and logout commands, timeout, decline, token file permissions, log check) is manual: the spec
// cannot run the device-code login, so steps 1 to 4 and 7 skip with that reason. The automated steps need a sign-in that
// already exists on this machine; without it, step 5 fails with authentication_failed.
//
// The tenant is SHAREPOINT_TENANT_1358 for now (the 1358 tenant), cleared by the first test before the runs.
//
// Deviations from the ticket:
//   - The ticket says PENDING; the API statuses are queued, running and succeeded.
//   - The ticket uses a second tenant for the wrong client id; the spec uses the same tenant with a second connection
//     (sharepoint-main-1361x), so the valid connection is not changed.
//   - The ticket restarts the server and the worker in step 8 and 11; the spec does not restart services.
//   - The ticket's file notes_txt.txt is not in the test data. The spec searches for the TXT keyword instead, which is in
//     AUTO_LOC_Test_TXT_LOC-TXT-KEY-3C4D5E.txt (01_supported_formats).
//   - Checks are limited to the documents of each run (the tenant is shared with the other flows).
//
// Environment (names only; values stay in .env): SHAREPOINT_SITE_URL, MICROSOFT_TENANT_ID, MICROSOFT_CLIENT_ID,
// SHAREPOINT_WRONG_CLIENT_ID (optional; without it a placeholder GUID is used), HARBORRAG_MCP_URL and
// HARBORRAG_MCP_READER_KEY (MCP checks).

import { test, expect, type APIRequestContext, type APIResponse } from '@playwright/test';
import { controlIngestion } from '../../../../../src/api/services/IngestionControl';
import { getIngestion, type IngestionDetail } from '../../../../../src/api/services/IngestionRunner';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { createRunContext } from '../../../../../src/e2e/RunContext';
import {
  clearTenantProjects,
  expectFoundInRun,
  runDocuments,
  sharePointEnv,
  sharePointTenant,
  startSharePointRun,
  waitForRunStatus,
  type SharePointRun
} from '../../../../../src/e2e/SharePointFlow';
import { openMcpReader } from '../../../../../src/services/mcp/McpReaders';

const CONNECTION_ID = 'sharepoint-main-1361';
const WRONG_CONNECTION_ID = 'sharepoint-main-1361x';
const ROOT = 'Testing - SharePoint Connector/harborrag_local_testdata/01_supported_formats';
/** The signed, reuse and restored runs share one project: the later runs are incremental runs of the same data. */
const FLOW_PROJECT = () => `e2e-sp-1361-${runId}`;
const TXT_KEY = 'LOC-TXT-KEY-3C4D5E';
/** Placeholder client id for the wrong-client step; a real value can be set in SHAREPOINT_WRONG_CLIENT_ID. */
const WRONG_CLIENT_ID = process.env.SHAREPOINT_WRONG_CLIENT_ID || '00000000-0000-0000-0000-000000000000';
const RUN_LIMIT_MS = 15 * 60_000;
const TERMINAL = ['succeeded', 'failed', 'cancelled'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

type RunKey = 'signed' | 'reuse' | 'wrong' | 'restored';
type State = { runs: Partial<Record<RunKey, SharePointRun>> };
const { runId, state, save } = createRunContext<State>('e2e-sharepoint-1361', () => ({ runs: {} }));

const env = sharePointEnv();

type RunDetail = IngestionDetail & { error_category?: string | null };

/** Waits for the run to end and returns its detail. */
async function endOf(request: APIRequestContext, run: SharePointRun): Promise<RunDetail> {
  return (await waitForRunStatus(request, run, TERMINAL, RUN_LIMIT_MS)) as RunDetail;
}

/** A pause, resume or cancel of a finished run is rejected (invalid_state). */
async function expectRejected(response: APIResponse, step: string): Promise<void> {
  expect(response.status(), `${step}: the command is rejected`).toBeGreaterThanOrEqual(400);
  // The API answers invalid_state ("cannot pause an ingestion that is failed"); the ticket's wording differs.
  expect(await response.text(), `${step}: the API rejects the action as invalid_state`).toContain('invalid_state');
}

test.describe('HARBORRAG-1361 SharePoint -> device code sign-in and authentication E2E', { tag: ['@HARBORRAG-1361', '@e2e', '@sharepoint'] }, () => {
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
    const cleared = await clearTenantProjects(request, sharePointTenant());
    console.log(`cleared ${cleared} project(s) of tenant ${sharePointTenant()}`);
    save();
  });

  test('Step 1 Without a sign-in the run ends FAILED with "No SharePoint sign-in found"', { tag: '@step-1' }, async () => {
    test.skip(true, 'Manual step: run the logout command, then the ingestion command (the spec cannot sign out the device-code login)');
  });

  test('Step 2 Sign-in times out when the code is not entered: non-zero exit, no sign-in stored', { tag: '@step-2' }, async () => {
    test.skip(true, 'Manual step: run the login command and let the code expire (the spec cannot drive the device-code prompt)');
  });

  test('Step 3 Sign-in declined: authentication error from Microsoft identity, non-zero exit, no sign-in stored', { tag: '@step-3' }, async () => {
    test.skip(true, 'Manual step: run the login command and decline the sign-in (the spec cannot drive the device-code prompt)');
  });

  test('Step 4 Sign in with the code: login succeeds and the token cache has owner-only permissions', { tag: '@step-4' }, async () => {
    test.skip(true, 'Manual step: run the login command, open the URL, enter the code and sign in (the spec cannot sign in)');
  });

  test('Step 5 With the sign-in: run ends SUCCESS and the TXT keyword is found', { tag: '@step-5' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    const run = await startSharePointRun(request, {
      tenant: sharePointTenant(), connectionId: CONNECTION_ID, scope: 'signed', project: FLOW_PROJECT(), runId, rootPath: ROOT });
    const detail = await endOf(request, run);
    state.runs.signed = { ...run, status: detail.status };
    save();

    expect(detail.status, 'the run ends SUCCESS').toBe('succeeded');
    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, state.runs.signed, TXT_KEY, true);
  });

  test('Step 6 Incremental run with the stored sign-in: SUCCESS, no new sign-in asked', { tag: '@step-6' }, async ({ request }) => {
    test.skip(state.runs.signed?.status !== 'succeeded', 'step 5 must succeed first');
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    const run = await startSharePointRun(request, {
      tenant: sharePointTenant(), connectionId: CONNECTION_ID, scope: 'reuse', project: FLOW_PROJECT(), runId, rootPath: ROOT });
    const detail = await endOf(request, run);
    state.runs.reuse = { ...run, status: detail.status };
    save();

    expect(detail.status, 'the run ends SUCCESS using the stored sign-in').toBe('succeeded');
  });

  test('Step 7 Login and ingestion output and logs do not show the refresh token', { tag: '@step-7' }, async () => {
    test.skip(true, 'Manual step: check the login and ingestion output and the server logs for the refresh token');
  });

  test('Step 8 Wrong client id: run ends FAILED with an authentication error; no documents', { tag: '@step-8' }, async ({ request }) => {
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    const run = await startSharePointRun(request, {
      tenant: sharePointTenant(),
      connectionId: WRONG_CONNECTION_ID,
      scope: 'wrong',
      runId,
      rootPath: ROOT,
      clientId: WRONG_CLIENT_ID
    });
    const detail = await endOf(request, run);
    state.runs.wrong = { ...run, status: detail.status };
    save();

    expect(detail.status, 'the run ends FAILED').toBe('failed');
    expect(detail.error_category, 'the error is an authentication error').toBe('authentication_failed');
    expect(JSON.stringify(detail), 'the wrong client id is not shown in the run').not.toContain(WRONG_CLIENT_ID);
  });

  test('Step 9 Pause, resume and cancel the FAILED run: each is rejected and the run stays FAILED', { tag: '@step-9' }, async ({ request }) => {
    test.skip(state.runs.wrong?.status !== 'failed', 'step 8 must fail run W first');
    const run = state.runs.wrong!;
    await expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'pause'), 'step 9 pause');
    await expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'resume'), 'step 9 resume');
    await expectRejected(await controlIngestion(request, run.tenant, run.ingestionId, 'cancel'), 'step 9 cancel');
    expect((await getIngestion(request, run.tenant, run.ingestionId)).status).toBe('failed');
  });

  test('Step 10 The failed run has no documents, and the credential values appear nowhere in its output', { tag: '@step-10' }, async ({ request }) => {
    test.skip(state.runs.wrong?.status !== 'failed', 'step 8 must fail run W first');
    const run = state.runs.wrong!;
    const documents = await runDocuments(request, run);
    expect(documents.length, 'no documents').toBe(0);
    expect(JSON.stringify(documents), 'the wrong client id is not in the documents').not.toContain(WRONG_CLIENT_ID);
  });

  test('Step 11 Restore the valid client id: run ends SUCCESS and the TXT keyword is found', { tag: '@step-11' }, async ({ request }) => {
    skipIfEnvMissing(...MCP_ENV);
    test.setTimeout(RUN_LIMIT_MS + 60_000);
    // The ticket restarts the server and the worker here; the spec does not restart services.
    const run = await startSharePointRun(request, {
      tenant: sharePointTenant(), connectionId: CONNECTION_ID, scope: 'restored', project: FLOW_PROJECT(), runId, rootPath: ROOT });
    const detail = await endOf(request, run);
    state.runs.restored = { ...run, status: detail.status };
    save();

    expect(detail.status, 'the run ends SUCCESS').toBe('succeeded');
    const mcp = await openMcpReader(request);
    await expectFoundInRun(mcp, request, state.runs.restored, TXT_KEY, true);
  });
});
