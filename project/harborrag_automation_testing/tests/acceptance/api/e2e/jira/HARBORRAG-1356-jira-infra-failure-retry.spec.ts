// HARBORRAG-1356 (E2E-FLOW-JIRA-05): Jira (project AIKH, 55 issues labelled auto-e2e-jira-harborrag-1356) -> run D cancelled while queued -> run E queued while the
// Temporal server is down, starts by itself when it is back -> run H paused, Qdrant stopped, resumed, ends with failed
// items -> pause, resume and cancel rejected -> Qdrant started, retry-failures -> retry ends SUCCESS -> retrieval.
//
// Step numbers match the steps of ticket HARBORRAG-1356. The setup check before them is not a ticket step.
//
// Tag @stops-services: steps 3, 4, 5 and 8 stop and start the Temporal server and Qdrant. Other E2E runs must not run at the
// same time. Find it with --grep @stops-services, or exclude it with --grep-invert @stops-services.
// Three tenants, one after another: D (steps 1-2), E (3-4), H (5-10). Tenants are e2e_jira_f05<d|e|h>_<run id>, where the
// run id is yyyymmdd_hhmmss. Steps run in order and share one run state file, so run with one worker. A step whose earlier
// step did not succeed is skipped.
//
// Deviations from the ticket. The ticket's description and its round 1 comment differ; the spec follows the description
// unless noted, and the API has no PARTIAL status and no retry_task_id (see HARBORRAG-1368, which has the same findings):
//   - Step 1: the run is accepted as queued (the start response), as the round 1 comment shows.
//   - Step 2: cancel of the queued run is accepted and the run ends CANCELLED; the ticket's message wording is not checked.
//   - Step 3: the first start is 202 with status queued (HARBORRAG-1526, Option A), as the ticket says.
//   - Step 4: run E is expected to end SUCCESS (description), not stay RUNNING (round 1 comment).
//   - Step 6: run H ends with status succeeded (the API has no PARTIAL status): the run is partial when some documents failed.
//   - Step 7: refusals use the API wording "cannot <action> an ingestion that is succeeded" (round 1 comment), not "already complete".
//   - Step 8: retry-failures answers with the new ingestion (IngestionOut), not with retry_task_id.
//     accepted_document_count is not in the response schema, so it is not checked.
//   - Step 10: the last item is found by its text ("Auto import task 40"); its Jira key (AIKH-2643) is not checked.
//
// Environment (names only; values stay in .env):
//   HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN   Jira access
//   HARBORRAG_V2_JIRA_PROJECT_KEY           must be AIKH for this run
//   HARBORRAG_E2E_TEMPORAL_SERVER_CONTAINER steps 3-4: docker stop/start of the Temporal server. Unset: those steps skip locally and fail on CI
//   HARBORRAG_E2E_QDRANT_CONTAINER          steps 5, 8: docker stop/start of Qdrant. Unset: those steps skip locally and fail on CI
//   QDRANT_URL                              step 8: Qdrant must answer again before the retry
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
import { jiraConnectionBodyWithJql } from '../../../../../src/services/atlassian/JiraConnection';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { expectError, expectRefusedState } from '../../../../../src/e2e/assertions';
import { listDocuments, openMcpReader } from '../../../../../src/services/mcp/McpReaders';
import { mentioning, searchHits } from '../../../../../src/services/mcp/McpVectorSearch';
import { waitUntil } from '../../../../../src/utils/waitUntil';

// ---- Fixture data (ticket HARBORRAG-1356) ----

const CONNECTION_ID = 'jira-main-1356';
const JIRA_PROJECT = config.atlassian.jiraProjectKey ?? '';
/** The connection reads the issues with the seed label of this flow: 55 issues. */
const ISSUE_COUNT = 55;
/** Paused once about half of the items are processed (concurrency 1). */
const PAUSE_AT = Math.floor(ISSUE_COUNT / 2);
/** Last item of the project, searched in step 10. */
const LAST_KEYWORD = 'Auto import task 40';

const TOP_K = 20;
const CONCURRENCY = 1;
const RUN_LIMIT_MS = 15 * 60_000;
const STEP_MARGIN_MS = 60_000;
const PROGRESS_LIMIT_MS = 10 * 60_000;
const DOCKER_LIMIT_MS = 2 * 60_000;
const QDRANT_READY_LIMIT_MS = 3 * 60_000;
const QDRANT_SETTLE_MS = 3 * 60_000; // step 8: wait after /readyz before retry-failures, so the worker can write again
const TEMPORAL_START_WAIT_MS = 60_000; // step 4: a queued run starts by itself within this time
const CANCEL_SETTLE_MS = 60_000; // step 2: the cancelled run must stay cancelled for this long

// ---- Environment and run state ----

const hasJira = Boolean(
  config.atlassian.jiraUrl && config.atlassian.email && config.atlassian.apiToken && JIRA_PROJECT
);
const TEMPORAL_ENV = ['TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

/** A document as the checks use it: the status and, for a failed one, the error category. */
type RunDocument = IngestionDocument & { error_category?: string | null };

type JiraInfraState = {
  /** Tenants D, E and H of this flow. Unique per run. */
  tenantD: string;
  tenantE: string;
  tenantH: string;
  projectD: string;
  projectE: string;
  projectH: string;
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
} = createRunContext<JiraInfraState>('e2e-jira-1356', (id) => ({
  tenantD: `e2e_jira_f05d_${id}`,
  tenantE: `e2e_jira_f05e_${id}`,
  tenantH: `e2e_jira_f05h_${id}`,
  projectD: `e2e-jira-f05d-${id}`,
  projectE: `e2e-jira-f05e-${id}`,
  projectH: `e2e-jira-f05h-${id}`
}));

/** Skips the step when an earlier step did not store what it needs (done is the stored value or undefined). */
const requireStep = (step: string, done: unknown): void =>
  test.skip(!done, `step ${step} must succeed first`);

/** Upserts a tenant's project and its connection (the whole project AIKH), through the API. */
async function upsertConnection(
  request: APIRequestContext,
  tenant: string,
  project: string
): Promise<void> {
  await ensureProject(request, tenant, project, `E2E Jira 1356 ${runId}`);
  await ensureConnection(
    request,
    tenant,
    project,
    CONNECTION_ID,
    jiraConnectionBodyWithJql({
      name: CONNECTION_ID,
      baseUrl: config.atlassian.jiraUrl,
      email: config.atlassian.email!,
      apiToken: config.atlassian.apiToken!,
      jql: `project = ${JIRA_PROJECT} AND labels = "auto-e2e-jira-harborrag-1356"`
    })
  );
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

/** Starts or stops one Docker container of the flow. */
function docker(action: 'stop' | 'start', container: string): void {
  execSync(`docker ${action} ${container}`, { stdio: 'inherit', timeout: DOCKER_LIMIT_MS });
}

// ---- Tests ----

test.describe(
  'HARBORRAG-1356 Jira -> Temporal and Qdrant down, partial run, retry E2E',
  { tag: ['@HARBORRAG-1356', '@e2e', '@jira', '@stops-services'] },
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

    test(
      'Step 1 Start run D with the worker running: the command is accepted and the state is queued',
      { tag: '@step-1' },
      async ({ request }) => {
        skipIfEnvMissing(...TEMPORAL_ENV);
        test.setTimeout(STEP_MARGIN_MS);

        await setTenantConcurrency(request, state.tenantD, CONCURRENCY);
        await upsertConnection(request, state.tenantD, state.projectD);
        const run = await startIngestion(
          request,
          state.tenantD,
          state.projectD,
          CONNECTION_ID,
          'incremental'
        );
        expect(run.status, 'the run of tenant D is queued').toBe('queued');
        state.runD = run.ingestion_id;
        saveState();

        const detail = await getIngestion(request, state.tenantD, run.ingestion_id);
        expect(['queued', 'running'], 'the API state is queued or running').toContain(detail.status);
      }
    );

    test(
      'Step 2 Cancel run D, wait 60 seconds: the cancel is accepted, the state is CANCELLED and stays CANCELLED, no items are processed, list_documents is empty',
      { tag: '@step-2' },
      async ({ request }) => {
        skipIfEnvMissing(...MCP_ENV);
        test.setTimeout(CANCEL_SETTLE_MS + STEP_MARGIN_MS);
        requireStep('1', state.runD);
        const ingestionId = state.runD!;

        expect(
          (await controlIngestion(request, state.tenantD, ingestionId, 'cancel')).status(),
          'cancel is accepted'
        ).toBe(200);
        await waitForStatus(request, state.tenantD, ingestionId, ['cancelled'], {
          limitMs: RUN_LIMIT_MS
        });

        await new Promise((resolve) => setTimeout(resolve, CANCEL_SETTLE_MS));
        const detail = await getIngestion(request, state.tenantD, ingestionId);
        expect(detail.status, 'run D stays CANCELLED').toBe('cancelled');
        expect(detail.counters.processed, 'no items are processed').toBe(0);

        expect(
          (await documentsOf(request, state.tenantD, ingestionId)).length,
          'the cancelled run has no documents'
        ).toBe(0);
        const mcp = await openMcpReader(request);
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
        await upsertConnection(request, state.tenantE, state.projectE);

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
        expect(documents.length, 'documents are stored').toBeGreaterThan(0);
        expect(
          new Set(documents.map((doc) => doc.document_id)).size,
          'no duplicate documents'
        ).toBe(documents.length);

        // Compare with the processed (SUCCESS) documents, not with a fixed count: a run can end SUCCESS with some
        // documents FAILED, and list_documents shows only the stored ones.
        const succeededRefs = refsWith(documents, 'succeeded');
        const mcp = await openMcpReader(request);
        const listed = await listDocuments(mcp, state.tenantE);
        expect(listed.complete).toBe(true);
        expect(listed.documents.length, 'list_documents shows the processed (succeeded) documents').toBe(
          succeededRefs.length
        );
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
        await upsertConnection(request, state.tenantH, state.projectH);
        const run = await startIngestion(
          request,
          state.tenantH,
          state.projectH,
          CONNECTION_ID,
          'incremental'
        );
        state.runH = run.ingestion_id;
        saveState();

        const running = await waitForProgress(
          request,
          state.tenantH,
          run.ingestion_id,
          PAUSE_AT,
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
      'Step 6 Run H ends SUCCESS: the items stored before the pause are SUCCESS, the rest FAILED with an error category',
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
        expect(failed.length, 'some documents failed (repeat run H if nothing failed)').toBeGreaterThan(0);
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
          await expectRefusedState(
            await controlIngestion(request, state.tenantH, ingestionId, action),
            `cannot ${action} an ingestion that is succeeded`,
            { exact: false }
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
        test.setTimeout(QDRANT_READY_LIMIT_MS + QDRANT_SETTLE_MS + STEP_MARGIN_MS);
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
        // The retry is sent only when GET /readyz answers 200, reports ready, and its qdrant check is ok.
        await waitUntil(
          'the API /readyz is 200 with qdrant ok after the Qdrant restart',
          async () => {
            const response = await call(request, 'GET', '/readyz', { caller: 'none' });
            if (response.status() !== 200) return false;
            const body = (await response.json()) as { status: string; checks: Record<string, string> };
            return body.status === 'ready' && body.checks?.qdrant === 'ok';
          },
          QDRANT_READY_LIMIT_MS
        );
        // /readyz answers before the worker's gRPC writes to Qdrant work again. Without this wait the retry can fail
        // with HarborStorageConnectionError on WriteVectorProjection (see HARBORRAG-1368 step 8).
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

        const detail: IngestionDetail = await waitForStatus(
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
        expect(refsWith(documents, 'succeeded'), 'only the failed items are processed again').toEqual(
          [...requireStored(state.failedRefs, 'step 6 must end run H first')].sort()
        );
        expect(refsWith(documents, 'failed'), 'no item fails in the retry').toEqual([]);
      }
    );

    test(
      'Step 10 list_documents and vector_search on tenant H: 55 documents with no duplicates; "Auto import task 40" is found',
      { tag: '@step-10' },
      async ({ request }) => {
        skipIfEnvMissing(...MCP_ENV);
        requireStep('8', state.retryH);

        const mcp = await openMcpReader(request);
        const listed = await listDocuments(mcp, state.tenantH);
        expect(listed.complete).toBe(true);
        expect(listed.documents.length, `list_documents shows the ${ISSUE_COUNT} documents`).toBe(
          ISSUE_COUNT
        );
        expect(new Set(listed.documents.map((doc) => doc.document_id)).size, 'no duplicates').toBe(
          listed.documents.length
        );

        const hits = await searchHits(mcp, state.tenantH, LAST_KEYWORD, TOP_K);
        expect(mentioning(hits, LAST_KEYWORD).length, `"${LAST_KEYWORD}" is found on tenant H`).toBeGreaterThan(
          0
        );
      }
    );
  }
);
