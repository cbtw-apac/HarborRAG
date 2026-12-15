// HARBORRAG-1367 (E2E-FLOW-CONF-04): Confluence with a revoked token -> ingestion FAILED -> pause, resume and cancel
// rejected -> list_documents empty -> token value appears nowhere -> token fixed, server and worker restarted ->
// ingestion SUCCESS -> retrieval.
//
// Step numbers match the steps of ticket HARBORRAG-1367. The setup check before them is not a ticket step.
//
// Tag @restarts-services: step 5 restarts the server and the Temporal worker, so other E2E runs must not run at the same
// time. Find it with --grep @restarts-services, or exclude it with --grep-invert @restarts-services.
// One tenant, e2e_conf_f04_<run id> (run id yyyymmdd_hhmmss). The connection confluence-main is updated through the API:
// step 1 with the revoked token, step 5 with the valid token. Steps run in order and share one run state file, so run
// with one worker. A step whose earlier step did not succeed is skipped.
//
// Data: one page, "CONF-1367 auth failure test data" (312017009, test space), labelled auto-e2e-confluence-harborrag-1367.
// It holds the keyword Cormorant-Eta-2208 and the table row "Graph edge QA - rich page" with Row-Falcon-4003. Record in
// docs/confluence-labels.md.
//
// Environment (names only; values stay in .env):
//   HARBORRAG_V2_CONFLUENCE_URL             site with the /wiki context, must be https://<site>.atlassian.net/wiki
//   HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN   Confluence access; the API token is the valid token
//   HARBORRAG_E2E_CONF_REVOKED_TOKEN        a token revoked in Atlassian: step 1 (the run must fail on it)
//   HARBORRAG_V2_CONFLUENCE_SPACE_KEY       must be the test space for this run
//   TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE   Temporal status checks (steps 1 to 6 skip without them)
//   HARBORRAG_MCP_URL, HARBORRAG_MCP_READER_KEY     the retrieval checks skip without them
//   HARBORRAG_E2E_RESTART_COMMAND           step 5: command that restarts the server and the Temporal worker. Unset: step 5 skips locally and fails on CI
//   CI                                      when set, a missing setting fails the run instead of skipping
//
// Not checked here: the CLI output and the server logs of step 4. The run is started through the API, and the repo has
// no reader for the server logs. Step 4 checks the API responses (run detail, control refusals, documents, connection).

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
import {
  controlIngestion,
  setTenantConcurrency,
  waitForStatus
} from '../../../../../src/api/services/IngestionControl';
import { config } from '../../../../../src/config/env';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { confluenceConnectionBody } from '../../../../../src/services/atlassian/ConfluenceConnection';
import {
  confluencePageRef,
  findPagesByLabel
} from '../../../../../src/services/atlassian/ConfluenceRefs';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { expectError } from '../../../../../src/e2e/assertions';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { listDocuments } from '../../../../../src/services/mcp/McpReaders';
import {
  hitsFromSource,
  mentioning,
  searchHits
} from '../../../../../src/services/mcp/McpVectorSearch';
import { waitUntil } from '../../../../../src/utils/waitUntil';

// ---- Fixture data (ticket HARBORRAG-1367) ----

const CONNECTION_ID = 'confluence-main';
const CONFLUENCE_SPACE = config.atlassian.confluenceSpaceKey ?? '';
/** Label on the run page; the connection ingests only pages that carry it. */
const E2E_LABEL = 'auto-e2e-confluence-harborrag-1367';
const PAGE_COUNT = 1;
const KEYWORD_TEXT = 'Cormorant-Eta-2208';
const KEYWORD_TABLE = 'Row-Falcon-4003';
const TABLE_ROW = 'Graph edge QA - rich page';
const PAGE_TITLE = 'CONF-1367 auth failure test data';
const AUTH_ERROR = /401|authori[sz]ation|authenticat|unauthori|credential|invalid.*token/i;
const refusedMessage = (action: string): string => `cannot ${action} an ingestion that is failed`;

const TOP_K = 20;
const RUN_LIMIT_MS = 15 * 60_000;
const STEP_MARGIN_MS = 60_000; // API reads, MCP reads and other short calls in a step
const RESTART_LIMIT_MS = 5 * 60_000;
const READY_LIMIT_MS = 3 * 60_000;

// ---- Environment and run state ----

const hasConfluence = Boolean(
  config.atlassian.confluenceUrl && config.atlassian.email && config.atlassian.apiToken
);
const TEMPORAL_ENV = ['TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

type ConfState = {
  /** One tenant for the whole flow: e2e_conf_f04_<run id>. */
  tenant: string;
  project: string;
  /** ID of the run page, found by its label in step 1 (the page is made by hand before the run). */
  pageId?: string;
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
} = createRunContext<ConfState>('e2e-confluence-1367', (id) => ({
  tenant: `e2e_conf_f04_${id}`,
  project: `e2e-conf-f04-${id}`
}));

const requirePageId = (): string =>
  requireStored(state.pageId, 'No run page: step 1 must find it first');
const requireFailedRun = (): string =>
  requireStored(state.failedIngestionId, 'step 1 must fail first');
const requireStep = (step: string, done: unknown): void =>
  test.skip(!done, `step ${step} must succeed first`);

/** MCP client on the test's own request context. */
async function mcpFor(request: APIRequestContext): Promise<McpClient> {
  const client = new McpClient(request, config.mcp.url, config.mcp.readerKey ?? '');
  await client.initialize();
  return client;
}

/** Connection body of the run. The token is the only part that differs between step 1 and step 5. */
const connectionBody = (apiToken: string) =>
  confluenceConnectionBody({
    name: CONNECTION_ID,
    baseUrl: config.atlassian.confluenceUrl!,
    email: config.atlassian.email!,
    apiToken,
    spaceKey: CONFLUENCE_SPACE,
    includeLabels: [E2E_LABEL]
  });

/** Upserts the connection with the given token, through the API. */
async function putConnection(request: APIRequestContext, apiToken: string): Promise<void> {
  await ensureConnection(
    request,
    state.tenant,
    state.project,
    CONNECTION_ID,
    connectionBody(apiToken)
  );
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

/** Hits of the run page for a keyword (vector_search, filtered to the page's source). */
async function pageHits(mcp: McpClient, keyword: string, pageId: string) {
  return hitsFromSource(
    await searchHits(mcp, state.tenant, keyword, TOP_K),
    confluencePageRef(CONFLUENCE_SPACE, pageId)
  );
}

// ---- Tests ----

test.describe(
  'HARBORRAG-1367 Confluence -> ingestion with revoked token, then fixed token E2E',
  { tag: ['@HARBORRAG-1367', '@e2e', '@confluence', '@restarts-services'] },
  () => {
    test.beforeAll(async () => {
      if (test.info().config.workers !== 1) {
        throw new Error('Run this spec with --workers=1: its steps share one run state file');
      }
      if (!hasConfluence && process.env.CI) {
        throw new Error(
          'HARBORRAG_V2_CONFLUENCE_URL, HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN must be set on CI'
        );
      }
    });

    test.afterAll(async () => {
      // The run leaves the tenant and the connection in place: the page is kept for the next run (docs/confluence-labels.md).
      test.setTimeout(2 * 60_000);
      const cleanup = await newEvidenceContext();
      await setTenantConcurrency(cleanup, state.tenant, null).catch((error) =>
        console.warn(`cleanup concurrency: ${error}`)
      );
      await cleanup.dispose();
    });

    test.beforeEach(() => {
      test.skip(
        !hasConfluence,
        'HARBORRAG_V2_CONFLUENCE_URL, HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN must be set in .env'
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

    test(
      'Step 1 Connection with the revoked token: the run ends FAILED with an authentication error and no stack trace',
      { tag: '@step-1' },
      async ({ request }) => {
        skipIfEnvMissing('HARBORRAG_E2E_CONF_REVOKED_TOKEN', ...TEMPORAL_ENV);
        test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);
        const revoked = config.atlassian.revokedApiToken!;

        // The run page is created by hand before the run (see docs/confluence-labels.md). Confluence search lags a write.
        let pages: Array<{ id: string; title: string }> = [];
        await waitUntil(`the run page with label ${E2E_LABEL}`, async () => {
          try {
            pages = await findPagesByLabel(request, {
              label: E2E_LABEL,
              space: CONFLUENCE_SPACE,
              expectedCount: PAGE_COUNT
            });
            return true;
          } catch {
            return false;
          }
        });
        expect(pages[0].title).toBe(PAGE_TITLE);
        state.pageId = pages[0].id;
        saveState();

        await ensureProject(request, state.tenant, state.project, `E2E Confluence 1367 ${runId}`);
        await putConnection(request, revoked);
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
          const body = await expectError(
            await controlIngestion(request, state.tenant, ingestionId, action),
            409,
            'invalid_state'
          );
          expect(body.error.message, `${action} is refused on the FAILED run`).toContain(
            refusedMessage(action)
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

        const mcp = await mcpFor(request);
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
        const token = config.atlassian.revokedApiToken!;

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
      'Step 6 Run again with the fixed token: the run ends SUCCESS with one document',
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
        expect(
          new Set(documents.map((doc) => doc.document_id)).size,
          'no duplicate documents'
        ).toBe(PAGE_COUNT);
        expect(documents.length, `${PAGE_COUNT} document`).toBe(PAGE_COUNT);
      }
    );

    test(
      'Step 7 vector_search "Cormorant-Eta-2208": the run page is returned with the keyword text',
      { tag: '@step-7' },
      async ({ request }) => {
        skipIfEnvMissing(...MCP_ENV);
        requireStep('6', state.successIngestionId);

        const mcp = await mcpFor(request);
        const hits = await pageHits(mcp, KEYWORD_TEXT, requirePageId());
        expect(hits, 'the run page is returned for the keyword').not.toEqual([]);
        expect(mentioning(hits, KEYWORD_TEXT).length, 'a hit contains the keyword').toBeGreaterThan(
          0
        );
      }
    );

    test(
      'Step 8 vector_search "Row-Falcon-4003": the table chunk of the run page is returned (row "Graph edge QA - rich page")',
      { tag: '@step-8' },
      async ({ request }) => {
        skipIfEnvMissing(...MCP_ENV);
        requireStep('6', state.successIngestionId);

        const mcp = await mcpFor(request);
        const hits = await pageHits(mcp, KEYWORD_TABLE, requirePageId());
        expect(hits, 'the table chunk is returned for the key').not.toEqual([]);
        expect(
          mentioning(hits, KEYWORD_TABLE, TABLE_ROW).length,
          'a hit holds the table row and the key'
        ).toBeGreaterThan(0);
      }
    );
  }
);
