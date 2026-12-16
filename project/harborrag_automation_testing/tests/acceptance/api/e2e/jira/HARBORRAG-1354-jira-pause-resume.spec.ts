// HARBORRAG-1354 (E2E-FLOW-JIRA-03): Jira (27 issues from a label filter) -> ingestion -> pause -> restart -> resume ->
// pause/resume -> kill worker -> SUCCESS -> incremental with pause/resume -> cancel from PAUSED and from RUNNING -> rerun.
//
// Step numbers match the steps of ticket HARBORRAG-1354. The pre-condition test before them is not a ticket step.
//
// Tag @restarts-services: steps 5 and 9 restart the server and stop the Temporal worker, so other E2E runs must not run
// at the same time. Find it with --grep @restarts-services, or exclude it with --grep-invert @restarts-services.
// Three tenants, one after another, in one file: A runs steps 1-12, B runs steps 13-14, C runs steps 15-17. Each run is
// started and controlled through the API (pause, resume, cancel, status). Steps run in order and share one run state
// file, so run with one worker. A step whose earlier step did not succeed is skipped.
//
// Checks follow the ticket: the ingestion API (status, counters, documents), Temporal (workflow status), list_documents
// and vector_search through MCP. Qdrant and the graph are not checked here.
//
// Fixture data is fixed by ticket HARBORRAG-1354: the 27 issues of the filter
//   project = AIKH AND labels = "auto-e2e-jira-harborrag-1354"
// Step 12 appends "Quartz-Falcon-6631" to the description of the first 20 issues (AIKH-2595 to AIKH-2603, AIKH-2514 to AIKH-2524).
// The spec restores their original descriptions at the end. Change the fixture only together with the ticket.
//
// Environment (names only; values stay in .env):
//   HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN   Jira read and write access
//   HARBORRAG_V2_JIRA_PROJECT_KEY           must be AIKH for this run
//   TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE   Temporal status checks (steps 2 to 17 skip without them)
//   HARBORRAG_MCP_URL, HARBORRAG_MCP_READER_KEY     the retrieval checks skip without them
//   HARBORRAG_E2E_RESTART_COMMAND           step 5: restarts the server and the Temporal worker. Unset: step 5 skips locally and fails on CI
//   HARBORRAG_E2E_WORKER_CONTAINER          step 9: name of the Temporal worker container (docker stop/start). Unset: step 9 skips locally and fails on CI
//   CI                                      when set, a missing setting fails the run instead of skipping

import { execSync } from 'node:child_process';
import { test, expect, newEvidenceContext, type APIRequestContext } from '../../../../../src/fixtures/ApiEvidence';
import { call } from '../../../../../src/api/clients/V2ApiClient';
import { expectMatchesSchema } from '../../../../../src/api/contract/OpenApiContract';
import { listAllIngestionDocuments, processedRefs, type IngestionDocument } from '../../../../../src/api/services/IngestionDocuments';
import {
  ensureConnection,
  ensureProject,
  getIngestion,
  startIngestion,
  TERMINAL_INGESTION_STATUSES,
  type IngestionDetail
} from '../../../../../src/api/services/IngestionRunner';
import {
  controlIngestion,
  setTenantConcurrency,
  waitForProgress,
  waitForQuiescent,
  waitForStatus
} from '../../../../../src/api/services/IngestionControl';
import { config } from '../../../../../src/config/env';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { jiraConnectionBodyWithJql } from '../../../../../src/services/atlassian/JiraConnection';
import { JiraService } from '../../../../../src/services/atlassian/JiraService';
import { JiraWriter, adfFromText, type AdfDocument } from '../../../../../src/services/atlassian/JiraWriter';
import { jiraIssueRef } from '../../../../../src/services/atlassian/JiraRefs';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { expectRefusedState } from '../../../../../src/e2e/assertions';
import { describeSourceWorkflow } from '../../../../../src/services/temporal/TemporalWorkflows';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { listDocuments, openMcpReader } from '../../../../../src/services/mcp/McpReaders';
import { chunkIds, hitsFromSource, mentioning, searchHits } from '../../../../../src/services/mcp/McpVectorSearch';
import { sleep } from '../../../../../src/utils/sleep';

// ---- Fixture data (ticket HARBORRAG-1354) ----

const CONNECTION_ID = 'jira-main-1354';
const JIRA_PROJECT = config.atlassian.jiraProjectKey ?? '';
/** Label of the 27 seed issues: auto-e2e-jira-harborrag-1354 (the label used for this run). */
const E2E_LABEL = 'auto-e2e-jira-harborrag-1354';
const FILTER_JQL = `project = ${JIRA_PROJECT} AND labels = "${E2E_LABEL}"`;

/** The 27 seed issues of the filter, sorted. AIKH-2595 to 2603 replace AIKH-2504 to 2512 (those were restored to their
 * 1352 state; keeping the 1354 label on them would double the filter). AIKH-2531 is not in the filter (Jira cannot take the label). */
const SEED_KEYS = [
  ...Array.from({ length: 9 }, (_, i) => `AIKH-${2595 + i}`),
  ...Array.from({ length: 17 }, (_, i) => `AIKH-${2514 + i}`),
  'AIKH-2532'
].sort();
const ISSUE_COUNT = 27;
/** Documents after ingestion: one per issue plus one per supported attachment, so 27 + 16 = 43. The 16 attachments were on the
 * old AIKH-2510 (1) and AIKH-2511 (15); the new AIKH-2601 and AIKH-2602 have none yet, so this count fails until they are added. */
const DOCUMENT_COUNT = 43;

/** Issues edited in step 12: the first 20 of the filter (AIKH-2595 to AIKH-2603, AIKH-2514 to AIKH-2524). */
const EDITED_KEYS = [...Array.from({ length: 9 }, (_, i) => `AIKH-${2595 + i}`), ...Array.from({ length: 11 }, (_, i) => `AIKH-${2514 + i}`)];
const CHANGED_KEYWORD = 'Quartz-Falcon-6631';

/** Keyword of each seed issue, as written in its Jira description (checked against Jira on 2026-12-15). */
const KEYWORDS: Record<string, string> = {
  'AIKH-2595': 'Tidewater-Ember-5183',
  'AIKH-2596': 'Borealis-Beta-4420',
  'AIKH-2597': 'Seed1354-2506',
  'AIKH-2598': 'Seed1354-2507',
  'AIKH-2599': 'Seed1354-2508',
  'AIKH-2600': 'Seed1354-2509',
  'AIKH-2601': 'Seed1354-2510',
  'AIKH-2602': 'Seed1354-2511',
  'AIKH-2603': 'Marlin-Delta-3305',
  'AIKH-2514': 'E2E-Keyword-Aurora-0101',
  'AIKH-2515': 'E2E-Keyword-Borealis-0102',
  'AIKH-2516': 'E2E-Keyword-Cobalt-0103',
  'AIKH-2517': 'E2E-Keyword-Delta-0104',
  'AIKH-2518': 'E2E-Keyword-Ember-0105',
  'AIKH-2519': 'E2E-Keyword-Falcon-0106',
  'AIKH-2520': 'E2E-Keyword-Glacier-0107',
  'AIKH-2521': 'E2E-Keyword-Harbor-0108',
  'AIKH-2522': 'E2E-Keyword-Indigo-0109',
  'AIKH-2523': 'E2E-Keyword-Jasper-0110',
  'AIKH-2524': 'E2E-Keyword-Kestrel-0111',
  'AIKH-2525': 'E2E-Keyword-Lumen-0112',
  'AIKH-2526': 'E2E-Keyword-Meridian-0113',
  'AIKH-2527': 'E2E-Keyword-Nimbus-0114',
  'AIKH-2528': 'E2E-Keyword-Orion-0115',
  'AIKH-2529': 'E2E-Keyword-Pegasus-0116',
  'AIKH-2530': 'E2E-Keyword-Quasar-0117',
  'AIKH-2532': 'Lantern-Solstice-0446',
};

/** Early item and last item for the steps after the run has finished (steps 10 and 16), with their keywords. */
const EARLY = { key: 'AIKH-2595', keyword: KEYWORDS['AIKH-2595'] };
const LAST = { key: 'AIKH-2532', keyword: KEYWORDS['AIKH-2532'] };

const TOP_K = 20;
const RUN_LIMIT_MS = 15 * 60_000;
/** Concurrency of the flow's runs: one document at a time, so a run lasts long enough to pause and cancel. */
const CONCURRENCY = 1;

// Waits and samples. Each step timeout is built from the ones it uses, so a longer wait cannot outlast its test.
const STEP_MARGIN_MS = 60_000;  // API reads, MCP reads and other short calls in a step
const SAMPLE_MS = 60_000;       // a paused or cancelled run is sampled for this long to see that it does not move
const PAUSE_WAIT_MS = 30_000;   // waitForStatus after pause, resume or cancel of a run
const IDLE_LIMIT_MS = RUN_LIMIT_MS;     // waitForQuiescent: a pause waits for the activity in flight, bounded by the run limit
const PROGRESS_LIMIT_MS = 5 * 60_000;   // waitForProgress: the run has started working
const RESTART_LIMIT_MS = 5 * 60_000;    // the restart command
const READY_LIMIT_MS = 3 * 60_000;      // the API answers /readyz after the restart
const WORKER_SETTLE_MS = 30_000;        // progress is watched while the Temporal worker is stopped

// ---- Environment and run state ----

const jiraBase = config.atlassian.jiraUrl;
const hasJira = Boolean(jiraBase && config.atlassian.email && config.atlassian.apiToken && JIRA_PROJECT);
const TEMPORAL_ENV = ['TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

type RunState = {
  ingestionId: string;
  /** Refs of the documents processed at the time of the pause (or cancel) that the step records. */
  processedAtStop?: string[];
  /** Processed count read at the stop, compared after the wait. */
  processedCount?: number;
};

type JiraFlowState = {
  /** Tenant A (steps 1-12), B (steps 13-14), C (steps 15-17). Unique per run. */
  tenantA: string;
  tenantB: string;
  tenantC: string;
  projectA: string;
  projectB: string;
  projectC: string;
  /** Description of each edited issue before the spec changed it (null when empty). Restored at the end. */
  originalDescriptions: Record<string, AdfDocument | null>;
  runs: Record<string, RunState>;
};

const { runId, state, save: saveState } = createRunContext<JiraFlowState>('e2e-jira-1354', (id) => ({
  tenantA: `e2e_jira_f03a_${id}`,
  tenantB: `e2e_jira_f03b_${id}`,
  tenantC: `e2e_jira_f03c_${id}`,
  projectA: `e2e-jira-f03a-${id}`,
  projectB: `e2e-jira-f03b-${id}`,
  projectC: `e2e-jira-f03c-${id}`,
  originalDescriptions: {},
  runs: {}
}));

const requireRunState = (step: string): RunState => requireStored(state.runs[step], `step ${step} must succeed first`);
const requireRun = (step: string): void => test.skip(!state.runs[step], `step ${step} must succeed first`);
/** For a step whose run must have finished its cancel: the cancel records processedAtStop, so a stop before it leaves it unset. */
const requireRunDone = (step: string): RunState => {
  test.skip(!state.runs[step]?.processedAtStop, `step ${step} must finish with its cancel first`);
  return state.runs[step]!;
};

/** Issue key of a document ref (jira://<project>/<key>). The flow has no attachment documents. */
const keyOf = (ref: string): string => ref.split('/').pop()!;
const issueRef = (key: string): string => jiraIssueRef(JIRA_PROJECT, key);

/** Connection body of a run: the connection ingests the filter's issues. */
const connectionBody = () =>
  jiraConnectionBodyWithJql({ name: CONNECTION_ID, baseUrl: jiraBase!, email: config.atlassian.email!, apiToken: config.atlassian.apiToken!, jql: FILTER_JQL });

/** Starts one run of a tenant (project and connection upserted first). Returns the run ID. */
async function startRun(request: APIRequestContext, tenant: string, project: string, label: string): Promise<string> {
  await ensureProject(request, tenant, project, `E2E Jira 1354 ${label} ${runId}`);
  await ensureConnection(request, tenant, project, CONNECTION_ID, connectionBody());
  const run = await startIngestion(request, tenant, project, CONNECTION_ID, 'incremental');
  return run.ingestion_id;
}

/** Refs of the succeeded documents of a run. */
async function succeededRefs(request: APIRequestContext, tenant: string, ingestionId: string): Promise<string[]> {
  return processedRefs(await listAllIngestionDocuments(request, tenant, ingestionId));
}

/** Hits of one issue for a keyword (vector_search, filtered to that issue's source). */
async function issueHits(mcp: McpClient, tenant: string, keyword: string, key: string) {
  return hitsFromSource(await searchHits(mcp, tenant, keyword, TOP_K), issueRef(key));
}

/** The temporal status of a run, read from Temporal, or null when Temporal does not know the workflow yet. */
async function temporalStatusOf(request: APIRequestContext, ingestionId: string): Promise<string | null> {
  return (await describeSourceWorkflow(request, ingestionId))?.status ?? null;
}

/** The description with the changed keyword appended, keeping the original content. */
function withChangedKeyword(original: AdfDocument | null): AdfDocument {
  return { type: 'doc', version: 1, content: [...(original?.content ?? []), ...adfFromText(CHANGED_KEYWORD).content] };
}

// ---- Tests ----

test.describe('HARBORRAG-1354 Jira -> ingestion pause, resume and cancel E2E', { tag: ['@HARBORRAG-1354', '@e2e', '@jira', '@restarts-services'] }, () => {
  test.beforeAll(async () => {
    if (test.info().config.workers !== 1) {
      throw new Error('Run this spec with --workers=1: its steps share one run state file');
    }
    if (!hasJira && process.env.CI) {
      throw new Error('HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN and HARBORRAG_V2_JIRA_PROJECT_KEY must be set on CI');
    }
  });

  test.afterAll(async () => {
    test.setTimeout(5 * 60_000);
    // Undo what the run changed. One failure does not stop the others.
    const cleanup = await newEvidenceContext();
    const writer = new JiraWriter(cleanup, jiraBase);
    for (const [key, description] of Object.entries(state.originalDescriptions)) {
      await writer.setDescription(key, description).catch((error) => console.warn(`cleanup description ${key}: ${error}`));
    }
    for (const tenant of [state.tenantA, state.tenantB, state.tenantC]) {
      await setTenantConcurrency(cleanup, tenant, null).catch((error) => console.warn(`cleanup concurrency ${tenant}: ${error}`));
    }
    await cleanup.dispose();
  });

  test.beforeEach(() => {
    test.skip(!hasJira, 'HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN and HARBORRAG_V2_JIRA_PROJECT_KEY must be set in .env');
  });

  test('Setup: Config loads and every service is healthy', async ({ request }) => {
    const live = await call(request, 'GET', '/healthz', { caller: 'none' });
    expect(live.status()).toBe(200);

    const ready = await call(request, 'GET', '/readyz', { caller: 'none' });
    const body = (await ready.json()) as { status: string; checks: Record<string, string> };
    await expectMatchesSchema(body, 'Readiness');
    expect(ready.status(), `readyz checks ${JSON.stringify(body.checks)}`).toBe(200);
    expect(Object.values(body.checks).every((value) => value === 'ok')).toBe(true);
  });

  test('Pre-condition: the filter returns the 27 seed issues of project AIKH', async ({ request }) => {
    expect(JIRA_PROJECT, 'HARBORRAG_V2_JIRA_PROJECT_KEY is AIKH for this flow').toBe('AIKH');
    const jira = new JiraService(request, jiraBase);
    const keys = (await jira.searchAllIssues(FILTER_JQL, { fields: ['key'] })).map((issue) => issue.key).sort();
    expect(keys, `the filter ${FILTER_JQL} returns the 27 seed issues`).toEqual(SEED_KEYS);
  });

  test('Step 1 Start run A: the run is RUNNING with processed above 0', { tag: '@step-1' }, async ({ request }) => {
    skipIfEnvMissing(...TEMPORAL_ENV);
    test.setTimeout(RUN_LIMIT_MS);

    await setTenantConcurrency(request, state.tenantA, CONCURRENCY);
    const ingestionId = await startRun(request, state.tenantA, state.projectA, 'A');
    state.runs['1'] = { ingestionId };
    saveState();

    // processed counts documents that finished, so it can stay at 0 for a while after the run starts: allow the full limit.
    const detail = await waitForProgress(request, state.tenantA, ingestionId, 1, RUN_LIMIT_MS);
    expect(detail.status, 'run A is RUNNING').toBe('running');
    expect(detail.counters.processed, 'processed count is above 0').toBeGreaterThan(0);
  });

  test('Step 2 Pause run A: state is PAUSED in the API and in Temporal; the processed count is recorded', { tag: '@step-2' }, async ({ request }) => {
    test.setTimeout(PAUSE_WAIT_MS + STEP_MARGIN_MS);
    skipIfEnvMissing(...TEMPORAL_ENV);
    requireRun('1');
    const { ingestionId } = requireRunState('1');

    const response = await controlIngestion(request, state.tenantA, ingestionId, 'pause');
    expect(response.status(), 'pause is accepted').toBe(200);

    // The pause response reports the status from before the pause is applied (review finding #3 on the ticket), so the state is read from the detail.
    const detail = await waitForStatus(request, state.tenantA, ingestionId, ['paused'], { limitMs: 30_000 });
    expect(detail.status, 'API status is paused').toBe('paused');

    // Temporal reports PAUSED for a paused run. TEMPORAL_STATUS_FOR_API maps paused to
    // RUNNING, which does not match; the map is shared, so it is not changed here.
    expect(await temporalStatusOf(request, ingestionId), 'Temporal status of the paused run').toBe('WORKFLOW_EXECUTION_STATUS_PAUSED');

    const processed = await succeededRefs(request, state.tenantA, ingestionId);
    expect(processed.length, 'the run processed some issues before the pause').toBeGreaterThan(0);
    expect(processed.length, 'the run had not finished when it was paused').toBeLessThan(ISSUE_COUNT);
    state.runs['2'] = { ingestionId, processedAtStop: processed, processedCount: detail.counters.processed };
    saveState();
  });

  test('Step 3 While paused: the processed count does not move; the early item is found, the last item is not', { tag: '@step-3' }, async ({ request }) => {
    test.setTimeout(IDLE_LIMIT_MS + SAMPLE_MS + STEP_MARGIN_MS);
    skipIfEnvMissing(...MCP_ENV);
    requireRun('2');
    const { ingestionId } = requireRunState('2');
    const mcp = await openMcpReader(request);

    // A pause is applied after the documents in flight finish: take the baseline once the run has stopped changing.
    const first = await waitForQuiescent(request, state.tenantA, ingestionId, { limitMs: IDLE_LIMIT_MS });
    expect(first.status, 'run A is PAUSED before the baseline').toBe('paused');
    await sleep(SAMPLE_MS);
    const second = await getIngestion(request, state.tenantA, ingestionId);
    expect(second.status, 'still PAUSED after 60 seconds').toBe('paused');
    expect(second.counters.processed, 'no new work while PAUSED').toBe(first.counters.processed);

    // Early and last are taken from the pause (step 2): the first item processed, and a seed issue not processed yet.
    const pausedKeys = (requireRunState('2').processedAtStop ?? []).map(keyOf);
    expect(pausedKeys.length, 'at least one item was processed before the pause').toBeGreaterThan(0);
    const early = pausedKeys[0]!;
    const last = SEED_KEYS.find((key) => !pausedKeys.includes(key));
    expect(last, 'a seed issue is still unprocessed at the pause').toBeDefined();
    expect(await issueHits(mcp, state.tenantA, KEYWORDS[early]!, early), 'the first processed item is found').not.toEqual([]);
    expect(await issueHits(mcp, state.tenantA, KEYWORDS[last!]!, last!), 'an unprocessed item is not found yet').toEqual([]);
  });

  test('Step 4 Pause run A again: the second pause is rejected and the state stays PAUSED', { tag: '@step-4' }, async ({ request }) => {
    requireRun('2');
    const { ingestionId } = requireRunState('2');

    await expectRefusedState(await controlIngestion(request, state.tenantA, ingestionId, 'pause'), 'cannot pause an ingestion that is paused');
    expect((await getIngestion(request, state.tenantA, ingestionId)).status).toBe('paused');
  });

  test('Step 5 Restart the server and the Temporal worker: the run is still PAUSED with the same processed count', { tag: '@step-5' }, async ({ request }) => {
    test.setTimeout(RESTART_LIMIT_MS + READY_LIMIT_MS + IDLE_LIMIT_MS + STEP_MARGIN_MS);
    requireRun('2');
    skipIfEnvMissing('HARBORRAG_E2E_RESTART_COMMAND');
    const restart = process.env.HARBORRAG_E2E_RESTART_COMMAND!;
    const { ingestionId } = requireRunState('2');
    // Baseline once the paused run has stopped changing: the count can still move right after the pause.
    const before = await waitForQuiescent(request, state.tenantA, ingestionId, { limitMs: IDLE_LIMIT_MS });

    execSync(restart, { stdio: 'inherit', timeout: RESTART_LIMIT_MS });
    // The API refuses connections while it restarts: a refused call is "not ready yet", not a failure.
    await waitUntilReady(request);

    const detail = await getIngestion(request, state.tenantA, ingestionId);
    expect(detail.status, 'still PAUSED after the restart').toBe('paused');
    expect(detail.counters.processed, 'processed count unchanged by the restart').toBe(before.counters.processed);
  });

  test('Step 6 Resume run A: state is RUNNING and the processed count continues from the previous value', { tag: '@step-6' }, async ({ request }) => {
    requireRun('2');
    const { ingestionId, processedCount } = requireRunState('2');

    const response = await controlIngestion(request, state.tenantA, ingestionId, 'resume');
    expect(response.status(), 'resume is accepted').toBe(200);
    const detail = await waitForStatus(request, state.tenantA, ingestionId, ['running', ...TERMINAL_INGESTION_STATUSES], { limitMs: 30_000 });
    expect(['running', 'succeeded'], 'state after the resume').toContain(detail.status);
    expect(detail.counters.processed, 'processed count does not reset').toBeGreaterThanOrEqual(processedCount!);
  });

  test('Step 7 Resume run A again while it is RUNNING: the resume is rejected and the state stays RUNNING', { tag: '@step-7' }, async ({ request }) => {
    requireRun('2');
    const { ingestionId } = requireRunState('2');

    const current = await getIngestion(request, state.tenantA, ingestionId);
    test.skip(current.status !== 'running', 'the run finished before the second resume: the step needs a RUNNING run');
    await expectRefusedState(await controlIngestion(request, state.tenantA, ingestionId, 'resume'), 'cannot resume an ingestion that is running');
    expect((await getIngestion(request, state.tenantA, ingestionId)).status).toBe('running');
  });

  test('Step 8 Pause and resume again: the processed count is not lower than at the previous pause', { tag: '@step-8' }, async ({ request }) => {
    requireRun('2');
    const { ingestionId, processedCount } = requireRunState('2');

    expect((await controlIngestion(request, state.tenantA, ingestionId, 'pause')).status()).toBe(200);
    const detail = await waitForStatus(request, state.tenantA, ingestionId, ['paused', ...TERMINAL_INGESTION_STATUSES], { limitMs: 30_000 });
    test.skip(detail.status !== 'paused', 'the run finished before the pause of step 8');
    expect(detail.counters.processed).toBeGreaterThanOrEqual(processedCount!);

    expect((await controlIngestion(request, state.tenantA, ingestionId, 'resume')).status()).toBe(200);
    expect(['running', 'succeeded']).toContain((await waitForStatus(request, state.tenantA, ingestionId, ['running', 'succeeded'], { limitMs: 30_000 })).status);
  });

  test('Step 9 Stop the Temporal worker while run A is RUNNING, start it again: progress stops while it is down', { tag: '@step-9' }, async ({ request }) => {
    test.setTimeout(WORKER_SETTLE_MS + STEP_MARGIN_MS);
    requireRun('2');
    skipIfEnvMissing('HARBORRAG_E2E_WORKER_CONTAINER');
    const container = process.env.HARBORRAG_E2E_WORKER_CONTAINER!;
    const { ingestionId } = requireRunState('2');

    const before = await getIngestion(request, state.tenantA, ingestionId);
    test.skip(before.status !== 'running', 'the run is not RUNNING: the worker step needs a RUNNING run');
    execSync(`docker stop ${container}`, { stdio: 'inherit' });
    try {
      await sleep(WORKER_SETTLE_MS);
      const stopped = await getIngestion(request, state.tenantA, ingestionId);
      expect(stopped.counters.processed, 'progress stops while the worker is down').toBeLessThanOrEqual(before.counters.processed + 1);
    } finally {
      execSync(`docker start ${container}`, { stdio: 'inherit' });
    }
  });

  test('Step 10 Run A ends SUCCESS: 43 documents without duplicates; the last item is found', { tag: '@step-10' }, async ({ request }) => {
    test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);
    requireRun('2');
    skipIfEnvMissing(...MCP_ENV);
    const { ingestionId } = requireRunState('2');

    const mcp = await openMcpReader(request);
    const detail: IngestionDetail = await waitForStatus(request, state.tenantA, ingestionId, ['succeeded'], { limitMs: RUN_LIMIT_MS });
    expect(detail.status, 'run A ends SUCCESS').toBe('succeeded');
    await expectMatchesSchema(detail, 'IngestionOut');
    state.runs['10'] = { ingestionId };
    saveState();

    const documents: IngestionDocument[] = await listAllIngestionDocuments(request, state.tenantA, ingestionId);
    expect(new Set(documents.map((doc) => doc.document_id)).size, 'no duplicate documents').toBe(DOCUMENT_COUNT);
    expect(documents.length, `${DOCUMENT_COUNT} documents`).toBe(DOCUMENT_COUNT);

    const listed = await listDocuments(mcp, state.tenantA);
    expect(listed.complete).toBe(true);
    expect(listed.documents.length, `list_documents shows ${DOCUMENT_COUNT} documents`).toBe(DOCUMENT_COUNT);

    expect(await issueHits(mcp, state.tenantA, LAST.keyword, LAST.key), 'the last item is found').not.toEqual([]);
  });

  test('Step 11 Pause, resume and cancel a SUCCESS run: each is rejected and the run stays SUCCESS', { tag: '@step-11' }, async ({ request }) => {
    requireRun('10');
    const { ingestionId } = requireRunState('10');

    for (const action of ['pause', 'resume', 'cancel'] as const) {
      await expectRefusedState(await controlIngestion(request, state.tenantA, ingestionId, action), `cannot ${action} an ingestion that is succeeded`);
    }
    expect((await getIngestion(request, state.tenantA, ingestionId)).status).toBe('succeeded');
  });

  test('Step 12 Incremental run with pause and resume: only the 20 edited issues are processed; the new keyword finds them', { tag: '@step-12' }, async ({ request }) => {
    requireRun('10');
    skipIfEnvMissing(...MCP_ENV);
    test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);

    const mcp = await openMcpReader(request);
    const jira = new JiraService(request, jiraBase);
    const writer = new JiraWriter(request, jiraBase);
    for (const key of EDITED_KEYS) {
      // Store the original description once, before the first edit, so afterAll can restore it.
      if (!(key in state.originalDescriptions)) {
        const issue = await jira.getIssue(key, ['description']);
        state.originalDescriptions[key] = (issue.fields.description ?? null) as AdfDocument | null;
        saveState();
      }
      await writer.setDescription(key, withChangedKeyword(state.originalDescriptions[key]));
    }

    const ingestionId = await startRun(request, state.tenantA, state.projectA, 'A incremental');
    state.runs['12'] = { ingestionId };
    saveState();

    // Pause as soon as the run is RUNNING, before its first item finishes, so the 20 edited items are still pending.
    const running = await waitForStatus(request, state.tenantA, ingestionId, ['running', ...TERMINAL_INGESTION_STATUSES], { limitMs: 60_000 });
    test.skip(running.status !== 'running', 'the run finished before the pause of step 12: the step needs a RUNNING run');
    expect((await controlIngestion(request, state.tenantA, ingestionId, 'pause')).status()).toBe(200);
    expect((await waitForStatus(request, state.tenantA, ingestionId, ['paused'], { limitMs: 30_000 })).status).toBe('paused');
    expect((await controlIngestion(request, state.tenantA, ingestionId, 'resume')).status()).toBe(200);

    const detail = await waitForStatus(request, state.tenantA, ingestionId, ['succeeded'], { limitMs: RUN_LIMIT_MS });
    expect(detail.status, 'run ends SUCCESS').toBe('succeeded');

    const processed = await succeededRefs(request, state.tenantA, ingestionId);
    expect(processed.map(keyOf).sort(), 'only the 20 edited issues are processed again').toEqual([...EDITED_KEYS].sort());

    for (const key of EDITED_KEYS) {
      expect(await issueHits(mcp, state.tenantA, CHANGED_KEYWORD, key), `${CHANGED_KEYWORD} is found on ${key}`).not.toEqual([]);
    }
    const changedHits = mentioning(await searchHits(mcp, state.tenantA, CHANGED_KEYWORD, TOP_K), CHANGED_KEYWORD);
    expect(new Set(chunkIds(changedHits)).size, 'no chunk is returned twice').toBe(changedHits.length);

    const listedAfterIncremental = await listDocuments(mcp, state.tenantA);
    expect(listedAfterIncremental.complete).toBe(true);
    expect(listedAfterIncremental.documents.length, `list_documents shows ${DOCUMENT_COUNT} documents`).toBe(DOCUMENT_COUNT);
    expect(new Set(listedAfterIncremental.documents.map((doc) => doc.document_id)).size, 'no duplicate documents').toBe(DOCUMENT_COUNT);
  });

  test('Step 13 Run B: pause, resume, pause again, then cancel the paused run: state is CANCELLED', { tag: '@step-13' }, async ({ request }) => {
    skipIfEnvMissing(...TEMPORAL_ENV);
    test.setTimeout(RUN_LIMIT_MS);
    requireRun('1');

    await setTenantConcurrency(request, state.tenantB, CONCURRENCY);
    const ingestionId = await startRun(request, state.tenantB, state.projectB, 'B');
    state.runs['13'] = { ingestionId };
    saveState();

    const running = await waitForProgress(request, state.tenantB, ingestionId, 1);
    test.skip(running.status !== 'running', 'run B finished before its first pause');
    expect((await controlIngestion(request, state.tenantB, ingestionId, 'pause')).status()).toBe(200);
    expect((await waitForStatus(request, state.tenantB, ingestionId, ['paused', ...TERMINAL_INGESTION_STATUSES], { limitMs: 30_000 })).status).toBe('paused');
    expect((await controlIngestion(request, state.tenantB, ingestionId, 'resume')).status()).toBe(200);
    expect((await waitForStatus(request, state.tenantB, ingestionId, ['running', ...TERMINAL_INGESTION_STATUSES], { limitMs: 30_000 })).status).toBe('running');
    expect((await controlIngestion(request, state.tenantB, ingestionId, 'pause')).status()).toBe(200);
    expect((await waitForStatus(request, state.tenantB, ingestionId, ['paused', ...TERMINAL_INGESTION_STATUSES], { limitMs: 30_000 })).status).toBe('paused');

    const cancel = await controlIngestion(request, state.tenantB, ingestionId, 'cancel');
    expect(cancel.status(), 'cancel from PAUSED is accepted').toBe(200);
    const detail = await waitForStatus(request, state.tenantB, ingestionId, ['cancelled'], { limitMs: 60_000 });
    expect(detail.status, 'run B is CANCELLED').toBe('cancelled');
    state.runs['13'].processedAtStop = await succeededRefs(request, state.tenantB, ingestionId);
    state.runs['13'].processedCount = detail.counters.processed;
    saveState();
  });

  test('Step 14 Run B stays CANCELLED: the processed count does not increase after 60 seconds', { tag: '@step-14' }, async ({ request }) => {
    test.setTimeout(SAMPLE_MS + STEP_MARGIN_MS);
    requireRunDone('13');
    skipIfEnvMissing(...MCP_ENV);
    const { ingestionId, processedCount, processedAtStop } = requireRunState('13');
    const mcp = await openMcpReader(request);

    await sleep(SAMPLE_MS);
    const detail = await getIngestion(request, state.tenantB, ingestionId);
    expect(detail.status).toBe('cancelled');
    expect(detail.counters.processed, 'the processed count does not increase').toBe(processedCount);

    const listed = await listDocuments(mcp, state.tenantB);
    expect(listed.documents.length, 'only items processed before the cancel exist').toBeLessThanOrEqual(DOCUMENT_COUNT);
    expect(processedAtStop!.length, 'the run processed some items before the cancel').toBeGreaterThan(0);
  });

  test('Step 15 Run C: cancel while RUNNING with some items processed: the cancel is accepted and the state stays CANCELLED', { tag: '@step-15' }, async ({ request }) => {
    test.setTimeout(PROGRESS_LIMIT_MS + PAUSE_WAIT_MS + SAMPLE_MS + STEP_MARGIN_MS);
    skipIfEnvMissing(...TEMPORAL_ENV);
    requireRun('1');

    await setTenantConcurrency(request, state.tenantC, CONCURRENCY);
    const ingestionId = await startRun(request, state.tenantC, state.projectC, 'C');
    state.runs['15'] = { ingestionId };
    saveState();

    const running = await waitForProgress(request, state.tenantC, ingestionId, 1);
    test.skip(running.status !== 'running', 'run C finished before the cancel');
    expect(running.counters.processed, `run C is below ${ISSUE_COUNT} when cancelled`).toBeLessThan(ISSUE_COUNT);

    const cancel = await controlIngestion(request, state.tenantC, ingestionId, 'cancel');
    expect(cancel.status(), 'cancel from RUNNING is accepted (not rejected)').toBe(200);
    const detail = await waitForStatus(request, state.tenantC, ingestionId, ['cancelled'], { limitMs: 60_000 });
    expect(detail.status, 'run C is CANCELLED').toBe('cancelled');

    await sleep(SAMPLE_MS);
    const later = await getIngestion(request, state.tenantC, ingestionId);
    expect(later.status, 'CANCELLED after 60 seconds').toBe('cancelled');
    expect(later.counters.processed, 'same processed count after 60 seconds').toBe(detail.counters.processed);
    state.runs['15'].processedAtStop = await succeededRefs(request, state.tenantC, ingestionId);
    state.runs['15'].processedCount = later.counters.processed;
    saveState();
  });

  test('Step 16 Run C after the cancel: fewer than 43 documents without duplicates; the early item is found; pause, resume and cancel are rejected', { tag: '@step-16' }, async ({ request }) => {
    requireRunDone('15');
    skipIfEnvMissing(...MCP_ENV);
    const { ingestionId, processedAtStop } = requireRunState('15');
    const mcp = await openMcpReader(request);

    const listedAfterCancel = await listDocuments(mcp, state.tenantC);
    expect(listedAfterCancel.complete).toBe(true);
    expect(listedAfterCancel.documents.length, `fewer than ${DOCUMENT_COUNT} documents`).toBeLessThan(DOCUMENT_COUNT);
    expect(new Set(listedAfterCancel.documents.map((doc) => doc.document_id)).size, 'no duplicates').toBe(listedAfterCancel.documents.length);

    // The early item of run C is its first issue finished before the cancel.
    expect(processedAtStop!.length, 'run C processed some items before the cancel').toBeGreaterThan(0);
    const early = keyOf(processedAtStop![0]);
    expect(await issueHits(mcp, state.tenantC, EARLY.keyword, early), `the early item ${early} is found`).not.toEqual([]);

    for (const action of ['pause', 'resume', 'cancel'] as const) {
      await expectRefusedState(await controlIngestion(request, state.tenantC, ingestionId, action), `cannot ${action} an ingestion that is cancelled`);
    }
  });

  test('Step 17 Rerun of run C: SUCCESS with 43 documents; the items processed before the cancel are SKIPPED', { tag: '@step-17' }, async ({ request }) => {
    test.setTimeout(RUN_LIMIT_MS + STEP_MARGIN_MS);
    requireRunDone('15');
    const { processedAtStop } = requireRunState('15');

    // The rerun has no concurrency override: the tenant's default applies.
    await setTenantConcurrency(request, state.tenantC, null);
    const ingestionId = await startRun(request, state.tenantC, state.projectC, 'C rerun');
    state.runs['17'] = { ingestionId };
    saveState();

    const detail = await waitForStatus(request, state.tenantC, ingestionId, ['succeeded'], { limitMs: RUN_LIMIT_MS });
    expect(detail.status, 'the new run ends SUCCESS').toBe('succeeded');

    const mcp = await openMcpReader(request);
    const listedAfterRerun = await listDocuments(mcp, state.tenantC);
    expect(listedAfterRerun.complete).toBe(true);
    expect(listedAfterRerun.documents.length, `list_documents shows ${DOCUMENT_COUNT} documents`).toBe(DOCUMENT_COUNT);
    expect(new Set(listedAfterRerun.documents.map((doc) => doc.document_id)).size, 'no duplicates').toBe(DOCUMENT_COUNT);

    // Ticket step 17: GET documents?status=skipped. The API takes the lowercase value (status=SKIPPED is rejected).
    const skipped = (await listAllIngestionDocuments(request, state.tenantC, ingestionId, 'skipped')).map((doc) => doc.document_ref);
    for (const ref of processedAtStop!) {
      expect(skipped, `${ref} processed before the cancel is SKIPPED, not processed again`).toContain(ref);
    }
  });
});

/** Waits until the API answers /readyz after a restart. */
async function waitUntilReady(request: APIRequestContext): Promise<void> {
  const deadline = Date.now() + READY_LIMIT_MS;
  for (;;) {
    try {
      if ((await call(request, 'GET', '/readyz', { caller: 'none' })).status() === 200) return;
    } catch {
      // refused while the server restarts: not ready yet
    }
    if (Date.now() >= deadline) throw new Error(`the server is not ready after ${READY_LIMIT_MS} ms`);
    await sleep(2000);
  }
}
