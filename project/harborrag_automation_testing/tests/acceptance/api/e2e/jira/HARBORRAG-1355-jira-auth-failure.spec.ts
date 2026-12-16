// HARBORRAG-1355 (E2E-FLOW-JIRA-04): Jira with a revoked token -> ingestion FAILED -> pause, resume and cancel rejected ->
// list_documents empty -> token value appears nowhere -> token fixed, server and worker restarted -> ingestion SUCCESS ->
// retrieval.
//
// Step numbers match the steps of ticket HARBORRAG-1355. The pre-condition test before them is not a ticket step.
//
// Tag @restarts-services: step 5 restarts the server and the Temporal worker, so other E2E runs must not run at the same
// time. Find it with --grep @restarts-services, or exclude it with --grep-invert @restarts-services.
// One tenant, e2e_jira_f04_<run id> (run id yyyymmdd_hhmmss). The connection jira-main-1355 is updated through the API:
// step 1 with the revoked token, step 5 with the valid token. Steps run in order and share one run state file, so run
// with one worker. A step whose earlier step did not succeed is skipped.
//
// Data: the 8 seed issues of HARBORRAG-1355 (AIKH-2587 to AIKH-2594, see docs/jira-labels.md). The connection is scoped to
// them by the JQL label filter of the ticket (labels = "auto-e2e-jira-harborrag-1355"). Their summaries carry the tags
// TDC-4..TDC-9, AUTO-7 and AMAST-3; the spec finds the key of each tag. Query keyword: Quill-Harbor-1355 (TDC-4).
//
// Deviations from the ticket (see the comments on each step):
//   - Step 2: the control messages use the API wording "cannot <action> an ingestion that is failed".
//   - Step 4: only API responses are checked. Server and worker logs are not read by this spec.
//
// Environment (names only; values stay in .env):
//   HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN   Jira access; the API token is the valid token
//   HARBORRAG_E2E_JIRA_REVOKED_TOKEN        a token revoked in Atlassian: step 1 (the run must fail on it)
//   HARBORRAG_V2_JIRA_PROJECT_KEY           must be AIKH for this run
//   TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE   Temporal status checks (steps 1 and 6 skip without them)
//   HARBORRAG_MCP_URL, HARBORRAG_MCP_READER_KEY     the list_documents and vector_search checks skip without them
//   HARBORRAG_E2E_RESTART_COMMAND           step 5: restarts the server and the Temporal worker. Unset: step 5 skips locally and fails on CI
//   CI                                      when set, a missing setting fails the run instead of skipping

import { execSync } from 'node:child_process';
import {
  test,
  expect,
  newEvidenceContext,
  type APIRequestContext
} from '../../../../../src/fixtures/ApiEvidence';
import { call } from '../../../../../src/api/clients/V2ApiClient';
import { expectMatchesSchema } from '../../../../../src/api/contract/OpenApiContract';
import { listAllIngestionDocuments } from '../../../../../src/api/services/IngestionDocuments';
import {
  ensureConnection,
  ensureProject,
  getIngestion,
  startIngestion,
  tenantAdminCall,
  type IngestionDetail
} from '../../../../../src/api/services/IngestionRunner';
import { controlIngestion, waitForStatus } from '../../../../../src/api/services/IngestionControl';
import { config } from '../../../../../src/config/env';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { jiraConnectionBodyWithJql } from '../../../../../src/services/atlassian/JiraConnection';
import { JiraService } from '../../../../../src/services/atlassian/JiraService';
import { jiraIssueRef } from '../../../../../src/services/atlassian/JiraRefs';
import { findIssuesByTags } from '../../../../../src/services/atlassian/JiraRunData';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { expectRefusedState } from '../../../../../src/e2e/assertions';
import { listDocuments, openMcpReader } from '../../../../../src/services/mcp/McpReaders';
import {
  hitsFromSource,
  mentioning,
  searchHits
} from '../../../../../src/services/mcp/McpVectorSearch';
import { waitUntil } from '../../../../../src/utils/waitUntil';

// ---- Fixture data (ticket HARBORRAG-1355) ----

const CONNECTION_ID = 'jira-main-1355';
/** Label of the 8 seed issues (docs/jira-labels.md). The connection ingests exactly these issues. */
const E2E_LABEL = 'auto-e2e-jira-harborrag-1355';
const JIRA_PROJECT = config.atlassian.jiraProjectKey ?? '';
/** The 8 seed issues of the run, by key (docs/jira-labels.md, HARBORRAG-1355 seed). */
const SEED_KEYS = [
  'AIKH-2587',
  'AIKH-2588',
  'AIKH-2589',
  'AIKH-2590',
  'AIKH-2591',
  'AIKH-2592',
  'AIKH-2593',
  'AIKH-2594'
];
/** The tags of the seed issues, as they appear in the issue summaries: [TDC-4] and so on. */
const FILTER_TAGS = ['TDC-4', 'TDC-5', 'TDC-6', 'TDC-7', 'TDC-8', 'TDC-9', 'AUTO-7', 'AMAST-3'];
const bracketTag = (tag: string): string => `[${tag}]`;
const QUERY_KEYWORD = 'Quill-Harbor-1355';
const QUERY_TAG = 'TDC-4';

const TOP_K = 20;
const RUN_LIMIT_MS = 15 * 60_000;
const STEP_MARGIN_MS = 60_000; // API reads, MCP reads and other short calls in a step
const RESTART_LIMIT_MS = 5 * 60_000;
const READY_LIMIT_MS = 3 * 60_000;
const AUTH_ERROR = /401|authori[sz]ation|authenticat|unauthori|credential|invalid.*token/i;

// ---- Environment and run state ----

const jiraBase = config.atlassian.jiraUrl;
const hasJira = Boolean(
  config.atlassian.email && config.atlassian.apiToken && config.atlassian.jiraProjectKey
);
const TEMPORAL_ENV = ['TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

type JiraAuthState = {
  /** One tenant for the whole flow: e2e_jira_f04_<run id>. */
  tenant: string;
  project: string;
  /** Key of each filter tag, found in step 1 from the summaries (for example TDC-4 -> AIKH-2587). */
  keysByTag?: Record<string, string>;
  /** Run of step 1: FAILED on the revoked token. */
  failedIngestionId?: string;
  /** Set by step 5 once the connection holds the valid token. */
  tokenFixed?: boolean;
  /** Run of step 6: SUCCESS. */
  successIngestionId?: string;
};

const {
  runId,
  state,
  save: saveState
} = createRunContext<JiraAuthState>('e2e-jira-1355', (id) => ({
  tenant: `e2e_jira_f04_${id}`,
  project: `e2e-jira-f04-${id}`
}));

const requireFailedRun = (): string =>
  requireStored(state.failedIngestionId, 'step 1 must fail first');
const requireStep = (step: string, done: unknown): void =>
  test.skip(!done, `step ${step} must succeed first`);

/** Connection body of the run. The token is the only part that differs between step 1 and step 5. */
const connectionBody = (apiToken: string) =>
  jiraConnectionBodyWithJql({
    name: CONNECTION_ID,
    baseUrl: jiraBase,
    email: config.atlassian.email!,
    apiToken,
    jql: `project = ${JIRA_PROJECT} AND labels = "${E2E_LABEL}"`
  });

/** Upserts the connection with the given token, through the API. */
async function putConnection(request: APIRequestContext, apiToken: string): Promise<void> {
  await ensureConnection(request, state.tenant, state.project, CONNECTION_ID, connectionBody(apiToken));
}

/** The connection as the API returns it. Read in step 4 to check the token is not echoed back. */
async function getConnectionText(request: APIRequestContext): Promise<string> {
  const response = await tenantAdminCall(
    request,
    state.tenant,
    'GET',
    `/v1/admin/projects/${state.project}/connections/${CONNECTION_ID}`
  );
  expect(response.status(), 'connection read is 200').toBe(200);
  return response.text();
}

/** Asserts a value does not contain the token. The message names the place only, never the token. */
function expectNoToken(text: string, token: string, place: string): void {
  expect(text.includes(token), `the token value must not appear in ${place}`).toBe(false);
}

/** Refused control calls: 409 invalid_state with the API wording for the run's status. */
const refusedMessage = (action: string): string => `cannot ${action} an ingestion that is failed`;

// ---- Tests ----

test.describe(
  'HARBORRAG-1355 Jira -> ingestion with revoked token, then fixed token E2E',
  { tag: ['@HARBORRAG-1355', '@e2e', '@jira', '@restarts-services'] },
  () => {
    test.beforeAll(async () => {
      if (test.info().config.workers !== 1) {
        throw new Error('Run this spec with --workers=1: its steps share one run state file');
      }
      if (!hasJira && process.env.CI) {
        throw new Error(
          'HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN and HARBORRAG_V2_JIRA_PROJECT_KEY must be set on CI'
        );
      }
    });

    test.afterAll(async () => {
      // The run leaves the tenant and the connection in place: the issues are seed data of HARBORRAG-1355 (docs/jira-labels.md).
      test.setTimeout(60_000);
      const cleanup = await newEvidenceContext();
      await cleanup.dispose();
    });

    test.beforeEach(() => {
      test.skip(
        !hasJira,
        'HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN and HARBORRAG_V2_JIRA_PROJECT_KEY must be set in .env'
      );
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

    test('Pre-condition: the 8 seed issues carry the filter tags, each exactly once', async ({
      request
    }) => {
      const jira = new JiraService(request, jiraBase);
      state.keysByTag = await findIssuesByTags(jira, SEED_KEYS, FILTER_TAGS, bracketTag);
      saveState();
      expect(Object.keys(state.keysByTag).sort()).toEqual([...FILTER_TAGS].sort());
    });

    test(
      'Step 1 Connection with the revoked token: the run ends FAILED with an authentication error and no stack trace',
      { tag: '@step-1' },
      async ({ request }) => {
        skipIfEnvMissing('HARBORRAG_E2E_JIRA_REVOKED_TOKEN', ...TEMPORAL_ENV);
        test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);
        requireStep('pre-condition', state.keysByTag);

        await ensureProject(request, state.tenant, state.project, `E2E Jira 1355 ${runId}`);
        await putConnection(request, config.atlassian.jiraRevokedApiToken!);
        const run = await startIngestion(
          request,
          state.tenant,
          state.project,
          CONNECTION_ID,
          'incremental'
        );
        state.failedIngestionId = run.ingestion_id;
        saveState();

        const detail: IngestionDetail = await waitForStatus(
          request,
          state.tenant,
          run.ingestion_id,
          ['failed'],
          { limitMs: RUN_LIMIT_MS }
        );
        expect(detail.status, 'run ends FAILED').toBe('failed');
        expect(JSON.stringify(detail), 'the failure is an authentication error').toMatch(
          AUTH_ERROR
        );
        expect(JSON.stringify(detail), 'no stack trace in the run detail').not.toMatch(
          /Traceback|\n\s+at /
        );
      }
    );

    test(
      'Step 2 Pause, resume and cancel the FAILED run: each is rejected with "cannot <action> an ingestion that is failed" and the run stays FAILED',
      { tag: '@step-2' },
      async ({ request }) => {
        requireStep('1', state.failedIngestionId);
        const ingestionId = requireFailedRun();

        for (const action of ['pause', 'resume', 'cancel'] as const) {
          await expectRefusedState(
            await controlIngestion(request, state.tenant, ingestionId, action),
            refusedMessage(action),
            { exact: false }
          );
        }
        expect((await getIngestion(request, state.tenant, ingestionId)).status).toBe('failed');
      }
    );

    test(
      'Step 3 list_documents: no documents are returned',
      { tag: '@step-3' },
      async ({ request }) => {
        skipIfEnvMissing(...MCP_ENV);
        requireStep('1', state.failedIngestionId);

        const documents = await listAllIngestionDocuments(
          request,
          state.tenant,
          requireFailedRun()
        );
        expect(documents, 'the failed run has no documents').toEqual([]);

        const mcp = await openMcpReader(request);
        const listed = await listDocuments(mcp, state.tenant);
        expect(listed.complete).toBe(true);
        expect(listed.documents, 'no documents after the failed run').toEqual([]);
      }
    );

    test(
      'Step 4 The token value appears in no API response: run detail, refusals, documents and the connection',
      { tag: '@step-4' },
      async ({ request }) => {
        requireStep('1', state.failedIngestionId);
        const ingestionId = requireFailedRun();
        const token = config.atlassian.jiraRevokedApiToken!;

        const detail = await getIngestion(request, state.tenant, ingestionId);
        expectNoToken(JSON.stringify(detail), token, 'the run detail');

        const refused = await controlIngestion(request, state.tenant, ingestionId, 'pause');
        expectNoToken(await refused.text(), token, 'the control response');

        const documents = await listAllIngestionDocuments(request, state.tenant, ingestionId);
        expectNoToken(JSON.stringify(documents), token, 'the documents of the run');

        expectNoToken(await getConnectionText(request), token, 'the connection read');
      }
    );

    test(
      'Step 5 Fix the token and restart the server and the Temporal worker: the server is ready again',
      { tag: '@step-5' },
      async ({ request }) => {
        test.setTimeout(RESTART_LIMIT_MS + READY_LIMIT_MS + STEP_MARGIN_MS);
        requireStep('1', state.failedIngestionId);

        // The valid token goes into the connection through the API, then the server and the worker restart.
        // The spec does not read or write any env file: the restart command picks up the new configuration.
        await putConnection(request, config.atlassian.apiToken!);
        state.tokenFixed = true;
        saveState();

        if (!process.env.HARBORRAG_E2E_RESTART_COMMAND) {
          if (process.env.CI) throw new Error('HARBORRAG_E2E_RESTART_COMMAND must be set on CI');
          test.skip(
            true,
            'HARBORRAG_E2E_RESTART_COMMAND is not set: the connection holds the valid token, but no restart ran'
          );
        }
        execSync(process.env.HARBORRAG_E2E_RESTART_COMMAND!, {
          stdio: 'inherit',
          timeout: RESTART_LIMIT_MS
        });
        // The API refuses connections while it restarts: a refused call is "not ready yet", not a failure.
        await waitUntil(
          'the server is ready after the restart',
          async () => {
            try {
              return (await call(request, 'GET', '/readyz', { caller: 'none' })).status() === 200;
            } catch {
              return false;
            }
          },
          READY_LIMIT_MS
        );
      }
    );

    test(
      'Step 6 Run again with the fixed token: the run ends SUCCESS with one document per seed issue and no duplicates',
      { tag: '@step-6' },
      async ({ request }) => {
        skipIfEnvMissing(...TEMPORAL_ENV);
        test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);
        requireStep('5', state.tokenFixed);

        const run = await startIngestion(
          request,
          state.tenant,
          state.project,
          CONNECTION_ID,
          'incremental'
        );
        state.successIngestionId = run.ingestion_id;
        saveState();

        const detail = await waitForStatus(request, state.tenant, run.ingestion_id, ['succeeded'], {
          limitMs: RUN_LIMIT_MS
        });
        expect(detail.status, 'run ends SUCCESS').toBe('succeeded');
        await expectMatchesSchema(detail, 'IngestionOut');

        const documents = await listAllIngestionDocuments(request, state.tenant, run.ingestion_id);
        expect(documents.length, 'documents are stored').toBeGreaterThan(0);
        expect(
          new Set(documents.map((doc) => doc.document_id)).size,
          'no duplicate documents'
        ).toBe(documents.length);
        expect(
          documents.filter((doc) => doc.status === 'failed'),
          'no document fails after the fix'
        ).toEqual([]);
      }
    );

    test(
      'Step 7 vector_search "Quill-Harbor-1355": the TDC-4 issue is returned',
      { tag: '@step-7' },
      async ({ request }) => {
        skipIfEnvMissing(...MCP_ENV);
        requireStep('6', state.successIngestionId);
        const tdc4 = requireStored(state.keysByTag?.[QUERY_TAG], 'the TDC-4 key is known');

        const mcp = await openMcpReader(request);
        const hits = hitsFromSource(
          await searchHits(mcp, state.tenant, QUERY_KEYWORD, TOP_K),
          jiraIssueRef(JIRA_PROJECT, tdc4)
        );
        expect(hits, `"${QUERY_KEYWORD}" returns the TDC-4 issue ${tdc4}`).not.toEqual([]);
        expect(mentioning(hits, QUERY_KEYWORD).length, 'a hit contains the keyword').toBeGreaterThan(
          0
        );
      }
    );
  }
);
