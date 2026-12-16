// HARBORRAG-1353 (E2E-FLOW-JIRA-02): Jira -> full ingestion, then incremental runs after an edit, a comment and a new
// issue, then a force run. After each run only the changed issues are processed, and retrieval stays correct: no
// chunk is returned twice and the content does not change after a force run.
//
// Steps run in order and share one run state (one tenant and one project per run). The run's issues are the three
// seed issues (label auto-e2e-jira-harborrag-1353) plus the issue step 7 creates. The seed label is different from the
// HARBORRAG-1352 label, so the 1352 run never picks these issues up.
//
// The spec writes to Jira: step 3 edits the description of the edited issue, step 5 adds a comment to the comment issue, step 7 creates
// an Improvement issue. At the end the spec restores the description and deletes its comment. The created issue stays
// in Jira with no label, assigned to the account in config (the account has no permission to delete issues, so delete it
// by hand when needed).
//
// Environment (names only; values stay in .env):
//   HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN   Jira (required)
//   HARBORRAG_E2E_JIRA_ASSIGNEE_ACCOUNT_ID   accountId of the assignee of the issue created in step 7 (optional)
//   TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE   step 1 (and so every later step) skips without them
//   HARBORRAG_MCP_URL, HARBORRAG_MCP_READER_KEY   the MCP checks (steps 4, 6, 9) skip without them
//   QDRANT_URL                               without it the Qdrant checks of steps 1, 2, 3, 5, 7, 8 are left out (noted in the report)
//   CI                                       when set, a missing setting fails the run instead of skipping
//
// Fixture data (keywords, texts, issue types) is fixed by ticket HARBORRAG-1353. The issue keys are fixed by the ticket (AIKH-2559, AIKH-2560, AIKH-2561); the pre-condition checks that the seed label is on exactly these. Change it only together with the ticket.
// Run with one worker. Steps read the run state file, so one step run with -g needs the same HARBORRAG_E2E_RUN_ID.

import { test, expect, request as playwrightRequest, type APIRequestContext } from '@playwright/test';
import { listAllIngestionDocuments } from '../../../../../src/api/services/IngestionDocuments';
import { runIngestionStep, type IngestionStepRecord } from '../../../../../src/api/services/IngestionRunner';
import { config, missingEnv } from '../../../../../src/config/env';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { jiraConnectionBody } from '../../../../../src/services/atlassian/JiraConnection';
import { JiraService } from '../../../../../src/services/atlassian/JiraService';
import { JiraWriter, adfFromText, type AdfDocument } from '../../../../../src/services/atlassian/JiraWriter';
import { findIssuesByTags, readIssueFields, searchKeysByLabel, waitUntilSearchable } from '../../../../../src/services/atlassian/JiraRunData';
import { commentChunkCount, contentsOf, expectChunksUntouched, readStores, type Stores, type StoreSnapshot } from '../../../../../src/e2e/IngestionStores';
import { createRunContext } from '../../../../../src/e2e/RunContext';
import { jiraIssueRef } from '../../../../../src/services/atlassian/JiraRefs';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { listDocuments } from '../../../../../src/services/mcp/McpReaders';
import { chunkIds, chunkSnapshot, mentioning, searchHits, type ChunkSnapshot } from '../../../../../src/services/mcp/McpVectorSearch';

// ---- Fixture data (ticket HARBORRAG-1353) ----

const CONNECTION_ID = 'jira-main-1353';
const JIRA_PROJECT = config.atlassian.jiraProjectKey ?? "";
const LABEL = 'auto-e2e-jira-harborrag-1353';
/** The seed issues of ticket HARBORRAG-1353 (Story, Task, Bug). The label check must find exactly these. */
const SEED_KEYS = ['AIKH-2559', 'AIKH-2560', 'AIKH-2561'];

/** The seed issues, found by label in the pre-condition test. Roles: Story (edited in step 3), Task (comment in step 5), Bug (never changed). */
type Seed = { keys: string[]; edit: string; comment: string; control: string };

const NEW_ISSUE_TYPE = 'Improvement';
const NEW_ISSUE_SUMMARY = 'Marlin-Delta-3305 new issue';
const NEW_ISSUE_DESCRIPTION = 'Marlin-Delta-3305 new issue';
const MARLIN_KEYWORD = 'Marlin-Delta-3305';
// The assignee of the issue that step 7 creates (config.e2e.jiraAssigneeAccountId; unset means no assignee).

const EDITED_DESCRIPTION = 'Zephyr-Gamma-9902 replaces Zephyr-Alpha-7731';
const OLD_SENTENCE = 'login timeout when SSO token expires';
const OLD_KEYWORD = 'Zephyr-Alpha-7731';
const NEW_KEYWORD = 'Zephyr-Gamma-9902';
const BOREALIS_KEYWORD = 'Borealis-Beta-4420';
const CONTROL_KEYWORD = 'Control-Gamma-5150';
const NEW_COMMENT = 'Comment-Kestrel-1003';
const EXISTING_COMMENTS = ['Comment-Kestrel-1001', 'Comment-Kestrel-1002'];
const COMMENT_KEYWORDS = [...EXISTING_COMMENTS, NEW_COMMENT];

const TOP_K = 20;
const RUN_LIMIT_MS = 15 * 60_000;

// ---- Environment and run state ----

const jiraBase = config.atlassian.jiraUrl;
const hasJira = Boolean(jiraBase && config.atlassian.email && config.atlassian.apiToken && config.atlassian.jiraProjectKey);
// Settings the tests below need. A missing one skips the tests that use it (fails on CI), see skipIfEnvMissing.
const TEMPORAL_ENV = ['TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE'];
// The reader key is bound to one tenant, so it must belong to the tenant this run creates.
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

type StepRecord = IngestionStepRecord;

type Jira02State = {
  tenant: string;
  project: string;
  /** Keys the connection is scoped to: the seed keys, plus the issue created in step 7. */
  issueKeys: string[];
  /** The seed issues and their roles, found by the pre-condition test. Undefined until then. */
  seed?: Seed;
  /** The description of editKey() before step 3 (ADF, or null when empty). Undefined until it is saved. */
  originalDescription?: AdfDocument | null;
  commentId?: string;
  newIssueKey?: string;
  steps: Record<string, StepRecord>;
  /** Chunks each keyword returned just before the force run (step 8), compared after it (step 9). */
  beforeForce?: Record<string, ChunkSnapshot[]>;
  /** What FalkorDB and Qdrant held after each ingestion step, compared with the next step. */
  stores: Record<string, StoreSnapshot>;
  done: string[];
};

const { runId, state, save: saveState } = createRunContext<Jira02State>('e2e-jira-1353', (id) => ({
  tenant: `e2e_jira_f02_${id}`,
  project: `e2e-jira-f02-${id}`,
  issueKeys: [],
  steps: {},
  stores: {},
  done: []
}));
// A state file written before the store checks existed has no `stores`.
state.stores ??= {};

// ---- Helpers local to this spec (the reusable ones live in src/) ----

const issueRef = (key: string): string => jiraIssueRef(JIRA_PROJECT, key);

/** Runs one ingestion of the run's connection, records what it processed, and checks it succeeded. */
async function runIngestion(request: APIRequestContext, step: string, mode: 'incremental' | 'force'): Promise<StepRecord> {
  const record = await runIngestionStep(request, state.tenant, step, {
    projectId: state.project,
    projectName: `E2E Jira 1353 ${runId}`,
    connectionId: CONNECTION_ID,
    connectionBody: jiraConnectionBody({
      name: CONNECTION_ID,
      // hasJira guarantees these are set (the tests skip otherwise).
      baseUrl: jiraBase!,
      email: config.atlassian.email!,
      apiToken: config.atlassian.apiToken!,
      projectKey: JIRA_PROJECT,
      issueKeys: state.issueKeys
    }),
    mode,
    limitMs: RUN_LIMIT_MS
  });
  state.steps[step] = record;
  saveState();
  return record;
}

/** Hits of one query for the run's tenant. */
const hitsFor = (mcp: McpClient, query: string) => searchHits(mcp, state.tenant, query, TOP_K);

// ---- Store checks: FalkorDB and Qdrant after each ingestion ----

/** Reads the run tenant's stores (checks in src/e2e/IngestionStores) and keeps the snapshot under `step` for the next step. */
async function recordStores(step: string, issueKeys: string[]): Promise<Stores> {
  const stores = await readStores(state.tenant, step, issueKeys, 'jira');
  state.stores[step] = stores.snapshot;
  saveState();
  return stores;
}

/** The previous step's snapshot, or undefined when it was not taken (for example after a partial rerun). */
const storesOf = (step: string): StoreSnapshot | undefined => state.stores[step];

/** The seed issues of the run. Throws until the pre-condition test has found them. */
const seed = (): Seed => {
  if (!state.seed) throw new Error('No seed issues: the pre-condition test must find them first');
  return state.seed;
};
const seedKeys = (): string[] => seed().keys;
const editKey = (): string => seed().edit;
const commentKey = (): string => seed().comment;
const controlKey = (): string => seed().control;

/** Finds the roles by the tag in each summary: (Story), (Task), (Bug). */
async function findSeed(jira: JiraService, keys: string[]): Promise<Seed> {
  const byTag = await findIssuesByTags(jira, keys, ['Story', 'Task', 'Bug']);
  return { keys: [...keys].sort(), edit: byTag.Story, comment: byTag.Task, control: byTag.Bug };
}

// ---- Tests ----

test.describe('HARBORRAG-1353 Jira incremental and force E2E', { tag: ['@HARBORRAG-1353', '@e2e', '@jira'] }, () => {
  // Every ingestion step waits for a real run (up to RUN_LIMIT_MS), and step 7 also waits for Jira search to index the
  // new issue. A run takes anywhere from a few seconds to over a minute, so the default 30 s test timeout is too short.
  test.describe.configure({ timeout: RUN_LIMIT_MS + 60_000 });

  let mcpContext: APIRequestContext | undefined;
  let mcp: McpClient | undefined;

  test.beforeAll(async () => {
    if (!hasJira && process.env.CI) {
      throw new Error('HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN and HARBORRAG_V2_JIRA_PROJECT_KEY must be set on CI');
    }
    // Without the MCP settings the MCP checks are skipped (fail on CI) by skipIfEnvMissing in each of those steps.
    if (missingEnv(...MCP_ENV).length > 0) return;
    mcpContext = await playwrightRequest.newContext();
    mcp = new McpClient(mcpContext, config.mcp.url, config.mcp.readerKey ?? '');
    await mcp.initialize();
  });

  test.afterAll(async () => {
    // Put back what the spec changed on Jira: the description of editKey() and the comment of step 5.
    if (hasJira && state.seed) {
      const context = await playwrightRequest.newContext();
      try {
        const writer = new JiraWriter(context);
        if (state.originalDescription !== undefined) await writer.setDescription(editKey(), state.originalDescription);
        if (state.commentId) {
          await writer.deleteComment(commentKey(), state.commentId);
          state.commentId = undefined;
          saveState();
        }
      } finally {
        await context.dispose();
      }
    }
    if (mcpContext) await mcpContext.dispose();
  });

  test.beforeEach(() => {
    test.skip(!hasJira, 'HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN and HARBORRAG_V2_JIRA_PROJECT_KEY must be set in .env');
  });

  test('Pre-condition: the seed issues carry the label and the comment issue has two comments', async ({ request }) => {
    const jira = new JiraService(request, jiraBase);
    // Step 7 creates its issue without the label, so the labelled set is exactly the seed issues.
    const labelled = await searchKeysByLabel(jira, JIRA_PROJECT, LABEL);
    expect([...labelled].sort(), `the label ${LABEL} is on exactly the ticket seed issues`).toEqual([...SEED_KEYS].sort());
    state.seed = await findSeed(jira, SEED_KEYS);
    state.issueKeys = [...new Set([...SEED_KEYS, ...state.issueKeys])];
    saveState();

    const comments = (await readIssueFields(jira, commentKey())).fields.comment.total;
    expect(comments, `${commentKey()} has the comments ${EXISTING_COMMENTS.join(' and ')} before the run`).toBeGreaterThanOrEqual(2);

    // Saved once: a rerun must restore the description the issue had before the first run.
    if (state.originalDescription === undefined) {
      const issue = await jira.getIssue(editKey(), ['description']);
      state.originalDescription = (issue.fields.description ?? null) as AdfDocument | null;
      saveState();
    }
  });

  test('Step 1 Full ingestion: the 3 seed issues are processed and stored as 3 documents', { tag: '@step-1' }, async ({ request }) => {
    skipIfEnvMissing(...TEMPORAL_ENV);
    const record = await runIngestion(request, 'step1', 'incremental');

    expect(record.processed, 'every seed issue is processed on the first run').toEqual(seedKeys().map(issueRef).sort());
    expect(record.documents, 'the run holds one document per seed issue').toBe(3);
    if (mcp) expect((await listDocuments(mcp, state.tenant)).documents.length, 'list_documents shows 3 documents').toBe(3);

    // The stores: one issue node and chunks per seed issue, and the 2 existing comments of the comment issue as comment nodes.
    const { snapshot, points } = await recordStores('step1', seedKeys());
    expect(snapshot.commentNodes, `FalkorDB holds one comment node per existing comment (${EXISTING_COMMENTS.length})`).toBe(EXISTING_COMMENTS.length);
    if (snapshot.qdrant) {
      expect(commentChunkCount(points, commentKey()), `Qdrant holds one comment chunk per existing comment of ${commentKey()}`).toBe(EXISTING_COMMENTS.length);
    }
    state.done.push('step1');
    saveState();
  });

  test('Step 2 Incremental run without change: nothing is processed, the edit keyword is returned once', { tag: '@step-2' }, async ({
    request
  }) => {
    test.skip(!state.done.includes('step1'), 'step 1 must pass first');

    const record = await runIngestion(request, 'step2', 'incremental');
    expect(record.processed, 'no issue is processed again when nothing changed').toEqual([]);
    expect(record.documents, 'the 3 documents are still there').toBe(3);
    // Ticket step 2: GET documents?status=skipped returns the 3 seed documents. The API takes the lowercase value.
    const skipped = await listAllIngestionDocuments(request, state.tenant, record.ingestionId, 'skipped');
    expect(skipped.map((doc) => doc.document_ref).sort(), 'all 3 seed documents are SKIPPED').toEqual(seedKeys().map(issueRef).sort());
    if (mcp) {
      expect((await listDocuments(mcp, state.tenant)).documents.length, 'list_documents still shows 3 documents').toBe(3);
      const hits = mentioning(await hitsFor(mcp, OLD_KEYWORD), editKey());
      expect(hits.length, `${OLD_KEYWORD} is found under ${editKey()}`).toBeGreaterThan(0);
      // Every hit must carry its chunk id in `id`, or the uniqueness check below compares placeholder values.
      expect(
        hits.every((hit) => typeof hit.id === 'string' && hit.id.length > 0),
        `hits carry id; keys of first hit: ${JSON.stringify(Object.keys(hits[0] ?? {}))}`
      ).toBe(true);
      expect(new Set(chunkIds(hits)).size, `${OLD_KEYWORD} chunks of ${editKey()} are returned once each`).toBe(hits.length);
    }

    // Nothing was processed, so neither store changed: same chunks, same chunk nodes, same comment nodes.
    const before = storesOf('step1');
    const { snapshot } = await recordStores('step2', seedKeys());
    expectChunksUntouched(before, snapshot, seedKeys(), 'no issue was processed');
    if (before) {
      expect(snapshot.chunkNodes, 'FalkorDB chunk nodes are unchanged').toBe(before.chunkNodes);
      expect(snapshot.commentNodes, 'FalkorDB comment nodes are unchanged').toBe(before.commentNodes);
    }
    state.done.push('step2');
    saveState();
  });

  test('Step 3 Edited description: only the edited issue is processed again', { tag: '@step-3' }, async ({ request }) => {
    test.skip(!state.done.includes('step2'), 'step 2 must pass first');

    await new JiraWriter(request, jiraBase).setDescription(editKey(), adfFromText(EDITED_DESCRIPTION));
    const record = await runIngestion(request, 'step3', 'incremental');
    expect(record.processed, 'only the edited issue is processed').toEqual([issueRef(editKey())]);

    // The edited issue holds the new text and none of the old; the other two issues keep exactly the chunks they had.
    const before = storesOf('step2');
    const { snapshot, points } = await recordStores('step3', seedKeys());
    expectChunksUntouched(before, snapshot, [commentKey(), controlKey()], 'only the edited issue was processed');
    if (snapshot.qdrant) {
      const contents = contentsOf(points, editKey());
      expect(contents.some((content) => content.includes(NEW_KEYWORD)), `a ${editKey()} chunk holds ${NEW_KEYWORD}`).toBe(true);
      expect(contents.filter((content) => content.includes(OLD_SENTENCE)), `no ${editKey()} chunk still holds the old sentence`).toEqual([]);
    }
    state.done.push('step3');
    saveState();
  });

  test('Step 4 Retrieval after the edit: the new keyword is found, the old sentence is gone, the control text stays', { tag: '@step-4' }, async () => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(!state.done.includes('step3'), 'step 3 must pass first');

    expect(mentioning(await hitsFor(mcp!, NEW_KEYWORD), editKey(), NEW_KEYWORD).length, `${NEW_KEYWORD} returns ${editKey()}`).toBeGreaterThan(0);
    expect(mentioning(await hitsFor(mcp!, OLD_SENTENCE), editKey(), OLD_SENTENCE), `the old sentence is no longer returned for ${editKey()}`).toEqual([]);
    expect(mentioning(await hitsFor(mcp!, BOREALIS_KEYWORD), commentKey(), BOREALIS_KEYWORD).length, `${commentKey()} is still found unchanged`).toBeGreaterThan(0);
    state.done.push('step4');
    saveState();
  });

  test('Step 5 Added comment: only the comment issue is processed again', { tag: '@step-5' }, async ({ request }) => {
    test.skip(!state.done.includes('step4'), 'step 4 must pass first');

    if (!state.commentId) state.commentId = await new JiraWriter(request, jiraBase).addComment(commentKey(), NEW_COMMENT);
    saveState();
    const record = await runIngestion(request, 'step5', 'incremental');
    expect(record.processed, 'only the commented issue is processed').toEqual([issueRef(commentKey())]);

    // The new comment is stored once next to the two old ones; the other two issues keep exactly the chunks they had.
    const before = storesOf('step3');
    const { snapshot, points } = await recordStores('step5', seedKeys());
    expectChunksUntouched(before, snapshot, [editKey(), controlKey()], 'only the commented issue was processed');
    expect(snapshot.commentNodes, 'FalkorDB holds one comment node per comment (2 old + 1 new)').toBe(COMMENT_KEYWORDS.length);
    if (snapshot.qdrant) {
      expect(commentChunkCount(points, commentKey()), `Qdrant holds one comment chunk per comment of ${commentKey()}`).toBe(COMMENT_KEYWORDS.length);
      expect(contentsOf(points, commentKey()).filter((content) => content.includes(NEW_COMMENT)).length, `${NEW_COMMENT} is stored once`).toBe(1);
    }
    state.done.push('step5');
    saveState();
  });

  test('Step 6 Comment retrieval: the new comment and the two existing comments are each found once under the comment issue', { tag: '@step-6' }, async () => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(!state.done.includes('step5'), 'step 5 must pass first');

    for (const keyword of COMMENT_KEYWORDS) {
      const hits = mentioning(await hitsFor(mcp!, keyword), commentKey(), keyword);
      expect(hits.length, `${keyword} is found under ${commentKey()}`).toBeGreaterThan(0);
      expect(new Set(chunkIds(hits)).size, `${keyword} is returned once`).toBe(hits.length);
    }
    state.done.push('step6');
    saveState();
  });

  test('Step 7 New issue: only the new issue is processed, 4 documents, nothing duplicated', { tag: '@step-7' }, async ({ request }) => {
    test.skip(!state.done.includes('step6'), 'step 6 must pass first');

    // Created once per run and without the seed label, so it does not join the run's label set and is not deleted.
    if (!state.newIssueKey) {
      state.newIssueKey = await new JiraWriter(request, jiraBase).createIssue({
        projectKey: JIRA_PROJECT,
        issueType: NEW_ISSUE_TYPE,
        summary: NEW_ISSUE_SUMMARY,
        description: NEW_ISSUE_DESCRIPTION,
        labels: [],
        assigneeAccountId: config.e2e.jiraAssigneeAccountId
      });
      saveState();
      // The ingestion finds issues by JQL, so the new issue must be searchable before the run starts.
      await waitUntilSearchable(new JiraService(request, jiraBase), state.newIssueKey);
    }
    const newKey = state.newIssueKey;
    if (!state.issueKeys.includes(newKey)) state.issueKeys = [...state.issueKeys, newKey];
    saveState();

    const record = await runIngestion(request, 'step7', 'incremental');
    expect(record.processed, 'only the new issue is processed').toEqual([issueRef(newKey)]);
    expect(record.documents, 'the run holds 4 documents').toBe(4);
    expect(new Set(record.processed).size, 'nothing is duplicated').toBe(record.processed.length);
    if (mcp) {
      expect((await listDocuments(mcp, state.tenant)).documents.length, 'list_documents shows 4 documents').toBe(4);
      expect(mentioning(await hitsFor(mcp, MARLIN_KEYWORD), newKey).length, `${MARLIN_KEYWORD} returns ${newKey}`).toBeGreaterThan(0);
    }

    // The new issue is in both stores; the three seed issues keep exactly the chunks they had.
    const before = storesOf('step5');
    const { snapshot, points } = await recordStores('step7', state.issueKeys);
    expectChunksUntouched(before, snapshot, seedKeys(), 'only the new issue was processed');
    if (before) expect(snapshot.commentNodes, 'FalkorDB comment nodes are unchanged').toBe(before.commentNodes);
    if (snapshot.qdrant) {
      expect(contentsOf(points, newKey).some((content) => content.includes(MARLIN_KEYWORD)), `a ${newKey} chunk holds ${MARLIN_KEYWORD}`).toBe(true);
    }
    state.done.push('step7');
    saveState();
  });

  test('Step 8 Force run: every document is evaluated again, the document count stays 4', { tag: '@step-8' }, async ({ request }) => {
    test.skip(!state.done.includes('step7'), 'step 7 must pass first');

    // Before the force run, record what each keyword returns, to compare after it (step 9).
    if (mcp) {
      state.beforeForce = {};
      for (const keyword of [NEW_KEYWORD, EXISTING_COMMENTS[0], CONTROL_KEYWORD]) {
        state.beforeForce[keyword] = chunkSnapshot(await hitsFor(mcp, keyword));
      }
      saveState();
    }

    const record = await runIngestion(request, 'step8', 'force');
    expect(record.processed, 'every issue is processed again').toEqual([...state.issueKeys].map(issueRef).sort());
    expect(record.documents, 'the document count stays 4').toBe(4);
    if (mcp) expect((await listDocuments(mcp, state.tenant)).documents.length, 'list_documents still shows 4 documents').toBe(4);

    // A force run evaluates every document again but must not duplicate anything: the stores hold the same number of
    // nodes and chunks, and the same chunk contents, as before it. (The chunk ids may change, the contents may not.)
    const before = storesOf('step7');
    const { snapshot } = await recordStores('step8', state.issueKeys);
    if (before) {
      expect(snapshot.chunkNodes, 'FalkorDB chunk nodes are unchanged by the force run').toBe(before.chunkNodes);
      expect(snapshot.commentNodes, 'FalkorDB comment nodes are unchanged by the force run').toBe(before.commentNodes);
      if (before.qdrant && snapshot.qdrant) {
        expect(snapshot.qdrant.contentHashes, 'Qdrant holds the same chunk contents as before the force run').toEqual(before.qdrant.contentHashes);
      }
    }
    state.done.push('step8');
    saveState();
  });

  test('Step 9 Retrieval after the force run: no chunk is returned twice, the content is unchanged', { tag: '@step-9' }, async () => {
    skipIfEnvMissing(...MCP_ENV);
    test.skip(!state.done.includes('step8'), 'step 8 must pass first');
    test.skip(!state.beforeForce, 'the snapshot before the force run was not taken');

    for (const [keyword, before] of Object.entries(state.beforeForce!)) {
      const hits = await hitsFor(mcp!, keyword);
      expect(new Set(chunkIds(hits)).size, `${keyword} returns no chunk_id twice`).toBe(hits.length);
      expect(chunkSnapshot(hits), `${keyword} returns the same content as before the force run`).toEqual(before);
    }
    state.done.push('step9');
    saveState();
  });
});
