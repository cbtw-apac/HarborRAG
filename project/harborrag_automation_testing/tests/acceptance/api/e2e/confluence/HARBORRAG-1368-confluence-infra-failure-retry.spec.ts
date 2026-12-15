// HARBORRAG-1368 (E2E-FLOW-CONF-05): Confluence -> run D FAILED (revoked token) -> cancel -> run E queued while the Temporal
// server is down, starts by itself when it is back -> run H paused, Qdrant stopped, resumed, ends SUCCESS with failed
// items -> pause, resume and cancel rejected -> Qdrant started, retry-failures -> retry ends SUCCESS -> retrieval.
//
// Step numbers match the steps of ticket HARBORRAG-1368. The setup check before them is not a ticket step.
//
// Tag @stops-services: steps 3, 4, 5, 8 stop and start the Temporal server and Qdrant. Other E2E runs must not run at the
// same time. Find it with --grep @stops-services, or exclude it with --grep-invert @stops-services.
// Three tenants, one after another: D (step 1-2), E (3-4), H (5-10). Tenants are e2e_conf_f05<d|e|h>_<run id>, where the
// run id is yyyymmdd_hhmmss. Steps run in order and share one run state file, so run with one worker. A step whose earlier
// step did not succeed is skipped.
//
// The ticket's wording is kept where it matters, with these deviations (see docs/confluence-labels.md):
//   - Data: 10 pages of this run, labelled auto-e2e-confluence-harborrag-1368. Page 10 holds "Cormorant-Eta-2208".
//   - Step 2: cancel of the FAILED run D is refused with 409 (as in HARBORRAG-1367 step 2), not CANCELLED as the ticket says.
//   - Run D fails on the revoked token (HARBORRAG_E2E_CONF_REVOKED_TOKEN), which is the only failure cause the ticket gives.
//   - Run H ends with status succeeded (the API has no PARTIAL status): the run is partial when some documents failed.
//   - retry-failures answers with the new ingestion (IngestionOut, /openapi.json), not with retry_task_id.
//
// Environment (names only; values stay in .env):
//   HARBORRAG_V2_CONFLUENCE_URL             site with the /wiki context, must be https://<site>.atlassian.net/wiki
//   HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN   Confluence access; the API token is the valid token
//   HARBORRAG_E2E_CONF_REVOKED_TOKEN        a token revoked in Atlassian: run D (step 1)
//   HARBORRAG_V2_CONFLUENCE_SPACE_KEY       must be the test space for this run
//   HARBORRAG_E2E_WORKER_CONTAINER          the Temporal worker container: must be running at the start (not stopped here)
//   HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER step 3-4: docker stop/start of the Temporal server. Unset: those steps skip locally and fail on CI
//   HARBORRAG_E2E_QDRANT_CONTAINER          steps 5, 8: docker stop/start of Qdrant. Unset: those steps skip locally and fail on CI
//   QDRANT_URL                              steps 8: Qdrant must answer again before the retry
//   TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE   Temporal status checks (steps 1 to 10 skip without them)
//   HARBORRAG_MCP_URL, HARBORRAG_MCP_READER_KEY     the retrieval checks skip without them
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
import {
  listAllIngestionDocuments,
  type IngestionDocument
} from '../../../../../src/api/services/IngestionDocuments';
import {
  ensureConnection,
  ensureProject,
  getIngestion,
  startIngestion,
  temporalConsistent,
  temporalStatus,
  tenantAdminCall,
  type IngestionDetail
} from '../../../../../src/api/services/IngestionRunner';
import {
  controlIngestion,
  setTenantConcurrency,
  waitForProgress,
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

// ---- Fixture data (ticket HARBORRAG-1368) ----

const CONNECTION_ID = 'confluence-main';
const CONFLUENCE_SPACE = config.atlassian.confluenceSpaceKey ?? '';
/** Label on every run page; the connection ingests only pages that carry it. */
const E2E_LABEL = 'auto-e2e-confluence-harborrag-1368';
const PAGE_COUNT = 20; // 20 scope pages: more items, so run H is still running when the step 5 pause comes
/** Keyword of the last page (number 10), searched in step 10. */
const LAST_PAGE_NUMBER = '10';
const LAST_KEYWORD = 'Cormorant-Eta-2208';

const TOP_K = 20;
const CONCURRENCY = 1;
const RUN_LIMIT_MS = 15 * 60_000;
const STEP_MARGIN_MS = 60_000;
const PROGRESS_LIMIT_MS = 5 * 60_000;
const DOCKER_LIMIT_MS = 2 * 60_000;
const QDRANT_READY_LIMIT_MS = 3 * 60_000;
const QDRANT_SETTLE_MS = 60_000; // step 8: wait after /readyz before retry-failures, so the worker can write again
const TEMPORAL_START_WAIT_MS = 60_000; // step 4: a queued run starts by itself within this time

// ---- Environment and run state ----

const hasConfluence = Boolean(
  config.atlassian.confluenceUrl && config.atlassian.email && config.atlassian.apiToken
);
const TEMPORAL_ENV = ['TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

/** A document as the checks use it: the status and, for a failed one, the error category. */
type RunDocument = IngestionDocument & { error_category?: string | null };

type ConfState = {
  /** Tenants D, E and H of this flow. Unique per run. */
  tenantD: string;
  tenantE: string;
  tenantH: string;
  projectD: string;
  projectE: string;
  projectH: string;
  /** ID of the last run page (number 10), used by the step 10 retrieval check. */
  lastPageId?: string;
  /** Ingestion IDs of the runs. */
  runD?: string;
  runE?: string;
  runH?: string;
  retryH?: string;
  /** Refs of the H documents that succeeded before the step 5 pause, and of the ones that failed afterwards. */
  succeededBeforePause?: string[];
  failedRefs?: string[];
  /** Set while a container is stopped by the flow, so afterAll starts it again. */
  temporalStopped?: boolean;
  qdrantStopped?: boolean;
};

const {
  runId,
  state,
  save: saveState
} = createRunContext<ConfState>('e2e-confluence-1368', (id) => ({
  tenantD: `e2e_conf_f05d_${id}`,
  tenantE: `e2e_conf_f05e_${id}`,
  tenantH: `e2e_conf_f05h_${id}`,
  projectD: `e2e-conf-f05d-${id}`,
  projectE: `e2e-conf-f05e-${id}`,
  projectH: `e2e-conf-f05h-${id}`
}));

/** Skips the step when an earlier step did not store what it needs (done is the stored value or undefined). */
const requireStep = (step: string, done: unknown): void =>
  test.skip(!done, `step ${step} must succeed first`);

/** MCP client on the test's own request context. */
async function mcpFor(request: APIRequestContext): Promise<McpClient> {
  const client = new McpClient(request, config.mcp.url, config.mcp.readerKey ?? '');
  await client.initialize();
  return client;
}

/** Connection body of the flow: the connection ingests only the labelled pages of the space. */
const connectionBody = (apiToken: string) =>
  confluenceConnectionBody({
    name: CONNECTION_ID,
    baseUrl: config.atlassian.confluenceUrl!,
    email: config.atlassian.email!,
    apiToken,
    spaceKey: CONFLUENCE_SPACE,
    includeLabels: [E2E_LABEL]
  });

/** Creates or updates a tenant's project and its connection with the given token, through the API. */
async function upsertConnection(
  request: APIRequestContext,
  tenant: string,
  project: string,
  apiToken: string
): Promise<void> {
  await ensureProject(request, tenant, project, `E2E Confluence 1368 ${runId}`);
  await ensureConnection(request, tenant, project, CONNECTION_ID, connectionBody(apiToken));
}

/** Refs of the documents of one run, read through the API. */
async function documentsOf(
  request: APIRequestContext,
  tenant: string,
  ingestionId: string
): Promise<RunDocument[]> {
  return (await listAllIngestionDocuments(request, tenant, ingestionId)) as RunDocument[];
}

/** Refs of the documents with one status, sorted. */
const refsWith = (documents: RunDocument[], status: string): string[] =>
  documents
    .filter((doc) => doc.status === status)
    .map((doc) => doc.document_ref)
    .sort();

/** Hits of one run page for a keyword (vector_search, filtered to that page's source). */
async function pageHits(mcp: McpClient, tenant: string, keyword: string, pageId: string) {
  return hitsFromSource(
    await searchHits(mcp, tenant, keyword, TOP_K),
    confluencePageRef(CONFLUENCE_SPACE, pageId)
  );
}

/** Starts or stops one Docker container of the flow. */
function docker(action: 'stop' | 'start', container: string): void {
  execSync(`docker ${action} ${container}`, { stdio: 'inherit', timeout: DOCKER_LIMIT_MS });
}

/** Asserts a control call was refused with 409 and the state error code, and that the message names the action and the state. */
async function expectRefused(
  response: Awaited<ReturnType<typeof controlIngestion>>,
  action: string,
  status: string
): Promise<void> {
  const body = await expectError(response, 409, 'invalid_state');
  expect(body.error.message, `${action} is refused on a ${status} run`).toContain(
    `cannot ${action} an ingestion that is ${status}`
  );
}

// ---- Tests ----

test.describe(
  'HARBORRAG-1368 Confluence -> Temporal and Qdrant down, partial run, retry E2E',
  { tag: ['@HARBORRAG-1368', '@e2e', '@confluence', '@stops-services'] },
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
      // Start what this flow stopped, so the services are up for the next run. One failure does not stop the others.
      test.setTimeout(5 * 60_000);
      const cleanup = await newEvidenceContext();
      if (state.temporalStopped && process.env.HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER) {
        try {
          docker('start', process.env.HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER);
        } catch (error) {
          console.warn(`cleanup start Temporal server: ${error}`);
        }
      }
      if (state.qdrantStopped && process.env.HARBORRAG_E2E_QDRANT_CONTAINER) {
        try {
          docker('start', process.env.HARBORRAG_E2E_QDRANT_CONTAINER);
        } catch (error) {
          console.warn(`cleanup start Qdrant: ${error}`);
        }
      }
      for (const tenant of [state.tenantD, state.tenantH]) {
        await setTenantConcurrency(cleanup, tenant, null).catch((error) =>
          console.warn(`cleanup concurrency ${tenant}: ${error}`)
        );
      }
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
      'Step 1 Start run D with the revoked token: the state is FAILED, matching Temporal',
      { tag: '@step-1' },
      async ({ request }) => {
        skipIfEnvMissing('HARBORRAG_E2E_CONF_REVOKED_TOKEN', ...TEMPORAL_ENV);
        test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);

        // The run pages are created by hand before the run (see docs/confluence-labels.md). Confluence search lags a write.
        let pages: Array<{ id: string; title: string }> = [];
        await waitUntil(`the ${PAGE_COUNT} run pages with label ${E2E_LABEL}`, async () => {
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
        state.lastPageId = requireStored(
          pages.find((page) => page.title === `CONF-1368 scope page ${LAST_PAGE_NUMBER}`)?.id,
          `no page titled CONF-1368 scope page ${LAST_PAGE_NUMBER}`
        );
        saveState();

        await setTenantConcurrency(request, state.tenantD, CONCURRENCY);
        await upsertConnection(
          request,
          state.tenantD,
          state.projectD,
          config.atlassian.revokedApiToken!
        );
        const run = await startIngestion(
          request,
          state.tenantD,
          state.projectD,
          CONNECTION_ID,
          'incremental'
        );
        state.runD = run.ingestion_id;
        saveState();

        const detail: IngestionDetail = await waitForStatus(
          request,
          state.tenantD,
          run.ingestion_id,
          ['failed'],
          { limitMs: RUN_LIMIT_MS }
        );
        expect(detail.status, 'run D is FAILED').toBe('failed');
        expect(
          temporalConsistent(detail.status, await temporalStatus(request, run.ingestion_id)),
          'Temporal shows the failed workflow'
        ).toBe(true);
      }
    );

    test(
      'Step 2 Cancel the FAILED run D: refused with "cannot cancel an ingestion that is failed"; the run stays FAILED; no documents',
      { tag: '@step-2' },
      async ({ request }) => {
        skipIfEnvMissing(...MCP_ENV);
        test.setTimeout(STEP_MARGIN_MS);
        requireStep('1', state.runD);
        const ingestionId = state.runD!;

        // The API accepts cancel only for a queued, running or paused run (see HARBORRAG-1367 step 2).
        await expectRefused(
          await controlIngestion(request, state.tenantD, ingestionId, 'cancel'),
          'cancel',
          'failed'
        );
        expect(
          (await getIngestion(request, state.tenantD, ingestionId)).status,
          'run D stays FAILED'
        ).toBe('failed');

        const mcp = await mcpFor(request);
        const listed = await listDocuments(mcp, state.tenantD);
        expect(listed.complete).toBe(true);
        expect(listed.documents, 'list_documents returns no documents for tenant D').toEqual([]);
      }
    );

    test(
      'Step 3 Temporal server down: run E is accepted as QUEUED, visible in the list, a second start is 409 already_running',
      { tag: '@step-3' },
      async ({ request }) => {
        skipIfEnvMissing('HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER');
        test.setTimeout(DOCKER_LIMIT_MS + STEP_MARGIN_MS);
        const container = process.env.HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER!;

        await setTenantConcurrency(request, state.tenantE, null);
        await upsertConnection(request, state.tenantE, state.projectE, config.atlassian.apiToken!);

        docker('stop', container);
        state.temporalStopped = true;
        saveState();

        expect(
          (await call(request, 'GET', '/healthz', { caller: 'none' })).status(),
          'the API stays healthy'
        ).toBe(200);

        const run = await startIngestion(
          request,
          state.tenantE,
          state.projectE,
          CONNECTION_ID,
          'incremental'
        );
        expect(run.status, 'first start is QUEUED').toBe('queued');
        state.runE = run.ingestion_id;
        saveState();

        const listed = await tenantAdminCall(
          request,
          state.tenantE,
          'GET',
          '/v1/admin/ingestions',
          { query: { project_id: state.projectE } }
        );
        expect(listed.status()).toBe(200);
        const items = (
          (await listed.json()) as {
            items: Array<{ ingestion_id: string; status: string; finished_at: string | null }>;
          }
        ).items;
        const seen = items.find((item) => item.ingestion_id === run.ingestion_id);
        expect(seen, 'run E is in the run list').toBeTruthy();
        expect(seen!.status).toBe('queued');
        expect(seen!.finished_at, 'run E has no finished_at').toBeNull();

        const second = await tenantAdminCall(
          request,
          state.tenantE,
          'POST',
          '/v1/admin/ingestions',
          {
            data: { project_id: state.projectE, connection_id: CONNECTION_ID, mode: 'incremental' }
          }
        );
        const body = await expectError(second, 409, 'already_running');
        expect(body.error.details.ingestion_id, 'the second start names the pending run E').toBe(
          run.ingestion_id
        );
      }
    );

    test(
      'Step 4 Temporal server up again: run E starts by itself and ends SUCCESS with no duplicate documents',
      { tag: '@step-4' },
      async ({ request }) => {
        skipIfEnvMissing('HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER', ...MCP_ENV);
        test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);
        requireStored(state.runE, 'step 3 must queue run E first');
        const ingestionId = state.runE!;
        const container = process.env.HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER!;

        docker('start', container);
        state.temporalStopped = false;
        saveState();

        // No new request is sent: the run must leave QUEUED by itself.
        const started = await waitForStatus(
          request,
          state.tenantE,
          ingestionId,
          ['running', 'succeeded'],
          { limitMs: TEMPORAL_START_WAIT_MS }
        );
        expect(['running', 'succeeded'], 'run E starts without a new request').toContain(
          started.status
        );

        const detail = await waitForStatus(request, state.tenantE, ingestionId, ['succeeded'], {
          limitMs: RUN_LIMIT_MS
        });
        expect(detail.status, 'run E ends SUCCESS').toBe('succeeded');

        const documents = await documentsOf(request, state.tenantE, ingestionId);
        expect(
          new Set(documents.map((doc) => doc.document_id)).size,
          'no duplicate documents'
        ).toBe(documents.length);
        expect(documents.length, `${PAGE_COUNT} documents`).toBe(PAGE_COUNT);

        const mcp = await mcpFor(request);
        const listed = await listDocuments(mcp, state.tenantE);
        expect(listed.complete).toBe(true);
        expect(listed.documents.length, 'list_documents shows the 10 documents').toBe(PAGE_COUNT);
      }
    );

    test(
      'Step 5 Run H with concurrency 1: paused at about half, Qdrant stopped, resumed; the state moves RUNNING, PAUSED, RUNNING',
      { tag: '@step-5' },
      async ({ request }) => {
        skipIfEnvMissing('HARBORRAG_E2E_QDRANT_CONTAINER', ...TEMPORAL_ENV);
        test.setTimeout(PROGRESS_LIMIT_MS + RUN_LIMIT_MS + STEP_MARGIN_MS);
        const container = process.env.HARBORRAG_E2E_QDRANT_CONTAINER!;

        await setTenantConcurrency(request, state.tenantH, CONCURRENCY);
        await upsertConnection(request, state.tenantH, state.projectH, config.atlassian.apiToken!);
        const run = await startIngestion(
          request,
          state.tenantH,
          state.projectH,
          CONNECTION_ID,
          'force'
        );
        state.runH = run.ingestion_id;
        saveState();

        // About half of the items: the run is paused once 5 of the 10 are processed.
        const running = await waitForProgress(
          request,
          state.tenantH,
          run.ingestion_id,
          PAGE_COUNT / 2,
          PROGRESS_LIMIT_MS
        );
        test.skip(running.status !== 'running', 'run H finished before the pause of step 5');

        expect(
          (await controlIngestion(request, state.tenantH, run.ingestion_id, 'pause')).status(),
          'pause is accepted'
        ).toBe(200);
        expect(
          (
            await waitForStatus(request, state.tenantH, run.ingestion_id, ['paused'], {
              limitMs: 60_000
            })
          ).status
        ).toBe('paused');
        state.succeededBeforePause = refsWith(
          await documentsOf(request, state.tenantH, run.ingestion_id),
          'succeeded'
        );
        saveState();

        docker('stop', container);
        state.qdrantStopped = true;
        saveState();

        expect(
          (await controlIngestion(request, state.tenantH, run.ingestion_id, 'resume')).status(),
          'resume is accepted'
        ).toBe(200);
        const resumed = await waitForStatus(request, state.tenantH, run.ingestion_id, ['running'], {
          limitMs: 60_000
        });
        expect(resumed.status, 'run H is RUNNING after the resume').toBe('running');
      }
    );

    test(
      'Step 6 Run H ends SUCCESS with some items FAILED: the items stored before the pause are SUCCESS, the rest FAILED with an error category',
      { tag: '@step-6' },
      async ({ request }) => {
        requireStep('5', state.succeededBeforePause);
        test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);
        const ingestionId = state.runH!;

        const detail = await waitForStatus(request, state.tenantH, ingestionId, ['succeeded'], {
          limitMs: RUN_LIMIT_MS
        });
        // A run that is still RUNNING here did not end within the limit: say so, not "status is not succeeded".
        expect(detail.status, 'run H ends within the time limit (not still RUNNING)').not.toBe(
          'running'
        );
        expect(
          detail.status,
          'run H ends with status succeeded (partial: some documents failed)'
        ).toBe('succeeded');

        const documents = await documentsOf(request, state.tenantH, ingestionId);
        const succeeded = refsWith(documents, 'succeeded');
        const failed = refsWith(documents, 'failed');
        expect(failed.length, 'some documents failed').toBeGreaterThan(0);
        expect(detail.counters.failed, 'the failed counter matches the failed documents').toBe(
          failed.length
        );

        const beforePause = requireStored(
          state.succeededBeforePause,
          'the pause of step 5 did not record the succeeded items'
        );
        expect(beforePause.length, 'some items were stored before the pause').toBeGreaterThan(0);
        for (const ref of beforePause) {
          expect(succeeded, `${ref} stored before the pause is SUCCESS`).toContain(ref);
        }
        for (const doc of documents.filter((item) => item.status === 'failed')) {
          expect(doc.error_category, `${doc.document_ref} has an error category`).toBeTruthy();
        }
        state.failedRefs = failed;
        saveState();
      }
    );

    test(
      'Step 7 Pause, resume and cancel run H: each is rejected with "cannot <action> an ingestion that is succeeded"; the run stays succeeded',
      { tag: '@step-7' },
      async ({ request }) => {
        requireStep('6', state.failedRefs);
        const ingestionId = state.runH!;

        for (const action of ['pause', 'resume', 'cancel'] as const) {
          await expectRefused(
            await controlIngestion(request, state.tenantH, ingestionId, action),
            action,
            'succeeded'
          );
        }
        expect((await getIngestion(request, state.tenantH, ingestionId)).status).toBe('succeeded');
      }
    );

    test(
      'Step 8 Qdrant up again, retry-failures on run H: HTTP 202 with a new ingestion',
      { tag: '@step-8' },
      async ({ request }) => {
        skipIfEnvMissing('HARBORRAG_E2E_QDRANT_CONTAINER');
        requireStep('6', state.failedRefs);
        test.setTimeout(QDRANT_READY_LIMIT_MS + STEP_MARGIN_MS);
        const container = process.env.HARBORRAG_E2E_QDRANT_CONTAINER!;
        const ingestionId = state.runH!;

        docker('start', container);
        state.qdrantStopped = false;
        saveState();
        await waitUntil(
          'Qdrant answers after the restart',
          async () => {
            try {
              return (
                await request.get(`${config.qdrant.url}/readyz`, { failOnStatusCode: false })
              ).ok();
            } catch {
              return false;
            }
          },
          QDRANT_READY_LIMIT_MS
        );
        // /readyz answers before the worker's gRPC writes to Qdrant work again. Without this wait the retry
        // failed with HarborStorageConnectionError on WriteVectorProjection (runs 5ae369b0, a retry sent right after the restart).
        await new Promise((resolve) => setTimeout(resolve, QDRANT_SETTLE_MS));

        const response = await tenantAdminCall(
          request,
          state.tenantH,
          'POST',
          `/v1/admin/ingestions/${ingestionId}/retry-failures`
        );
        expect(response.status(), 'retry-failures is accepted').toBe(202);
        const retry = (await response.json()) as { ingestion_id: string; status: string };
        await expectMatchesSchema(retry, 'IngestionOut');
        expect(retry.ingestion_id, 'the retry is a new ingestion').not.toBe(ingestionId);
        state.retryH = retry.ingestion_id;
        saveState();
      }
    );

    test(
      'Step 9 The retry ends SUCCESS and processes only the failed items',
      { tag: '@step-9' },
      async ({ request }) => {
        requireStep('8', state.retryH);
        test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);
        const retryId = state.retryH!;

        const detail = await waitForStatus(
          request,
          state.tenantH,
          retryId,
          ['succeeded', 'failed'],
          { limitMs: RUN_LIMIT_MS }
        );
        expect(detail.status, 'the retry ends SUCCESS').toBe('succeeded');
        expect(
          temporalConsistent(
            detail.status,
            await temporalStatus(request, retryId, detail.workflow_id)
          ),
          'Temporal shows the retry workflow'
        ).toBe(true);

        const documents = await documentsOf(request, state.tenantH, retryId);
        const processed = refsWith(documents, 'succeeded');
        expect(processed, 'only the failed items are processed again').toEqual(
          [...requireStored(state.failedRefs, 'step 6 must end run H first')].sort()
        );
        expect(refsWith(documents, 'failed'), 'no item fails in the retry').toEqual([]);
      }
    );

    test(
      'Step 10 list_documents and vector_search on tenant H: 20 documents with no duplicates; "Cormorant-Eta-2208" returns the last page',
      { tag: '@step-10' },
      async ({ request }) => {
        skipIfEnvMissing(...MCP_ENV);
        requireStep('8', state.retryH);

        const mcp = await mcpFor(request);
        const listed = await listDocuments(mcp, state.tenantH);
        expect(listed.complete).toBe(true);
        expect(listed.documents.length, `list_documents shows the ${PAGE_COUNT} documents`).toBe(
          PAGE_COUNT
        );
        expect(new Set(listed.documents.map((doc) => doc.document_id)).size, 'no duplicates').toBe(
          listed.documents.length
        );

        const hits = await pageHits(
          mcp,
          state.tenantH,
          LAST_KEYWORD,
          requireStored(state.lastPageId, 'step 1 must find the run pages')
        );
        expect(hits, `"${LAST_KEYWORD}" returns the last page`).not.toEqual([]);
        expect(mentioning(hits, LAST_KEYWORD).length, 'a hit contains the keyword').toBeGreaterThan(
          0
        );
      }
    );
  }
);
