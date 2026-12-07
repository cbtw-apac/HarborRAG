// HARBORRAG-1352 (E2E-FLOW-JIRA-01): Jira -> ingestion (queued -> running -> succeeded) -> stored
// issues, comments, attachments and graph edges are retrievable; an unsupported attachment is skipped.
//
// Steps run in order and share one run state (one tenant and one project per run). Step 2 takes a snapshot of
// the Jira issues before it starts the ingestion; steps 3-11 compare against that snapshot, not live Jira.
//
// Run: one worker, one run id. Steps 3-11 read the run that step 2 created through the state file, so a single
// step run with -g needs the same HARBORRAG_E2E_RUN_ID as the step 2 run (otherwise it skips).
//
// Environment (names only; values stay in .env):
//   HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN
//                                           Jira site and API token for jira-main-1352 (required)
//   TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE   step 2 (and so every later step) skips without them
//   QDRANT_URL                              steps 4-5 skip without it
//   HARBORRAG_MCP_URL, HARBORRAG_MCP_READER_KEY   steps 6-11 skip without them (key of the run tenant)
//   CI                                      when set, a missing setting fails the run instead of skipping
//
// Fixture data (keys, keywords, file names, the 15-file count) is fixed by ticket HARBORRAG-1352.
// Change it only together with the ticket. Run issues: found at step 2 among the Jira issues with the seed label, by the tag in each summary ([AUTO-7], [AMAST-3], [TDC-5], [TDC-4]).
//
// Shared helpers live in src/: Jira reads and snapshot (services/atlassian), jira-main-1352 connection body
// (services/atlassian), ingestion API calls and polling (api/services), run state file (e2e/RunContext),
// shared assertions (e2e/assertions), SSE parsing (utils/sse-events), Qdrant scroll (services/qdrant), MCP reads and search (services/mcp),
// Temporal status (services/temporal).

import { test, expect, request as playwrightRequest, type APIRequestContext } from '@playwright/test';
import { call } from '../../../../../src/api/clients/V2ApiClient';
import { expectMatchesSchema } from '../../../../../src/api/contract/OpenApiContract';
import { listAllIngestionDocuments } from '../../../../../src/api/services/IngestionDocuments';
import {
  ensureConnection,
  ensureProject,
  getIngestion,
  pollUntilTerminal,
  settlePair,
  temporalConsistent,
  startIngestion,
  tenantAdminCall,
  type CallMethod,
  type IngestionDetail
} from '../../../../../src/api/services/IngestionRunner';
import { config, missingEnv } from '../../../../../src/config/env';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { graphDataReader } from '../../../../../src/services/falkor/GraphDataReader';
import { IngestionGraphReader } from '../../../../../src/services/falkor/IngestionGraphReader';
import { splitAttachments, type JiraAttachment } from '../../../../../src/services/atlassian/JiraAttachments';
import { jiraConnectionBody } from '../../../../../src/services/atlassian/JiraConnection';
import { JiraService } from '../../../../../src/services/atlassian/JiraService';
import { jiraTimeMs, snapshotIssuesByLabel, type JiraSnapshot } from '../../../../../src/services/atlassian/JiraRunData';
import { requireSnapshot, type JiraRunRoles, type RunState } from '../../../../../src/services/atlassian/JiraRunState';
import { jiraAttachmentRef, jiraIssueRef } from '../../../../../src/services/atlassian/JiraRefs';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { expectNoAttachmentChunkWith as expectNoHits, isFilled } from '../../../../../src/e2e/assertions';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { graphRelationTypes, graphTriplets, listDocuments, listSources } from '../../../../../src/services/mcp/McpReaders';
import { attachmentHitsContaining, vectorSearch } from '../../../../../src/services/mcp/McpVectorSearch';
import { scrollAll } from '../../../../../src/services/qdrant/QdrantScroll';
import { parseSse } from '../../../../../src/utils/sse-events';
import { describeSourceWorkflow } from '../../../../../src/services/temporal/TemporalWorkflows';

// ---- Fixture data (ticket HARBORRAG-1352) ----

const PROJECTS_CONNECTION_ID = 'jira-main-1352';
const JIRA_PROJECT = config.atlassian.jiraProjectKey ?? "";
const SEED_LABEL = 'auto-e2e-jira-harborrag-1352';

// The run issues are roles, not numbers: step 2 finds them by the tag in each summary (see findRoles).

const ISSUE_TEXT_KEYWORD = 'ATTBUG-3-05';
const COMMENT_KEYWORDS = ['Comment-Kestrel-1001', 'Comment-Kestrel-1002'];
const ZEPHYR_QUERY = 'Zephyr-Alpha-7731 SSO token';
const ZEPHYR_KEYWORD = 'Zephyr-Alpha-7731';

const PDF_FILE = 'AUTO_Test_PDF_10_Pages_AUTO-PDF-KEY-4B7E2D.pdf';
const PDF_KEYWORD = 'AUTO-PDF-KEY-4B7E2D';
const YML_FILE = 'AUTO_LOC_Test_YML_LOC-YML-KEY-6A5B4C.yml';
const UNSUPPORTED_KEYWORDS = ['LOC-YML-KEY-6A5B4C', 'LOC-YML-NEW-1D2E3F'];

/** The 15 supported attachments on the attachments issue and the keywords each one carries in its content. */
const SUPPORTED_ATTACHMENTS: Array<{ file: string; keywords: string[] }> = [
  { file: 'AUTO_Test_PDF_10_Pages_AUTO-PDF-KEY-4B7E2D.pdf', keywords: ['AUTO-PDF-KEY-4B7E2D', 'LOC-PDF-NEW-7E8F9A'] },
  { file: 'AUTO_Test_DOCX_10_Pages_AUTO-DOCX-KEY-9F2A1C.docx', keywords: ['AUTO-DOCX-KEY-9F2A1C', 'LOC-DOCX-NEW-8F9A0B'] },
  { file: 'AUTO_Test_PPTX_10_Slides_AUTO-PPTX-KEY-E1F5B9.pptx', keywords: ['AUTO-PPTX-KEY-E1F5B9', 'LOC-PPTX-NEW-9A0B1C'] },
  { file: 'AUTO_Test_XLSX_10_Sheets_AUTO-XLSX-KEY-C8D3A6.xlsx', keywords: ['AUTO-XLSX-KEY-C8D3A6', 'LOC-XLSX-NEW-0B1C2D'] },
  { file: 'AUTO_Test_Image_AUTO-PNG-KEY-6A4C2E.png', keywords: ['AUTO-PNG-KEY-6A4C2E', 'LOC-PNG-NEW-2B8C9D'] },
  { file: 'AUTO_Test_Image_AUTO-JPG-KEY-3D9F7B.jpg', keywords: ['AUTO-JPG-KEY-3D9F7B', 'LOC-JPG-NEW-3A7B8C'] },
  { file: 'AUTO_LOC_Test_CSV_LOC-CSV-KEY-5E6F7A.csv', keywords: ['LOC-CSV-KEY-5E6F7A', 'LOC-CSV-NEW-8A1B2C'] },
  { file: 'AUTO_LOC_Test_MD_LOC-MD-KEY-1A2B3C.md', keywords: ['LOC-MD-KEY-1A2B3C', 'LOC-MD-NEW-7C3D4E'] },
  { file: 'AUTO_LOC_Test_MARKDOWN_LOC-MARKDOWN-KEY-2B3C4D.markdown', keywords: ['LOC-MARKDOWN-KEY-2B3C4D', 'LOC-MARKDOWN-NEW-9B2C3D'] },
  { file: 'AUTO_LOC_Test_TXT_LOC-TXT-KEY-3C4D5E.txt', keywords: ['LOC-TXT-KEY-3C4D5E', 'LOC-TXT-NEW-6D4E5F'] },
  { file: 'AUTO_LOC_Test_HTML_LOC-HTML-KEY-4D5E6F.html', keywords: ['LOC-HTML-KEY-4D5E6F', 'LOC-HTML-NEW-5E5F6A'] },
  { file: 'AUTO_LOC_Test_ODT_LOC-ODT-KEY-6F7A8B.odt', keywords: ['LOC-ODT-KEY-6F7A8B', 'LOC-ODT-NEW-A1B2C3'] },
  { file: 'AUTO_LOC_Test_EPUB_LOC-EPUB-KEY-8B9C0D.epub', keywords: ['LOC-EPUB-KEY-8B9C0D', 'LOC-EPUB-NEW-E5C5D6'] },
  { file: 'AUTO_LOC_Test_DOC_LOC-DOC-KEY-9C0D1E.doc', keywords: ['LOC-DOC-KEY-9C0D1E', 'LOC-DOC-NEW-0E1F2A'] },
  { file: 'AUTO_LOC_Test_Image_LOC-JPEG-KEY-7A8B9C.jpeg', keywords: ['LOC-JPEG-KEY-7A8B9C', 'LOC-JPEG-NEW-4F6A7B'] }
];
const SUPPORTED_ATTACHMENT_COUNT = 15;

// ---- Environment and run state ----

const jiraBase = config.atlassian.jiraUrl;
const hasJira = Boolean(jiraBase && config.atlassian.email && config.atlassian.apiToken && config.atlassian.jiraProjectKey);
// Settings the tests below need. A missing one skips the tests that use it (fails on CI), see skipIfEnvMissing.
const TEMPORAL_ENV = ['TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE'];
// The reader key is bound to one tenant, so it must belong to the tenant this run creates.
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

// One run = one tenant (e2e_jira_f01_<run id>) so the stored data is unique and traceable. The run id and the state
// file (kept so later steps survive a worker restart) come from createRunContext.
const { runId, state, save: saveState } = createRunContext<RunState>('e2e-jira-1352', (id) => ({
  tenant: `e2e_jira_f01_${id}`,
  project: `e2e-jira-f01-${id}`,
  statusSeen: []
}));

/** The run issues by role. Throws if step 2 has not found them. */
const requireRoles = (): JiraRunRoles => requireStored(state.roles, 'No run roles: step 2 must find them first');
const attachmentsIssue = (): string => requireRoles().attachments;
const pdfYmlIssue = (): string => requireRoles().pdfYml;
const commentsIssue = (): string => requireRoles().comments;
const zephyrIssue = (): string => requireRoles().zephyr;

/** Finds the run issues by the tag in their summary, e.g. [TDC-4]. Each tag must be on exactly one issue of the snapshot. */
function findRoles(snapshot: JiraSnapshot): JiraRunRoles {
  const byTag = (tag: string): string => {
    const keys = snapshot.issueKeys.filter((key) => snapshot.issues[key].summary.includes(`[${tag}]`));
    if (keys.length !== 1) throw new Error(`expected one run issue tagged [${tag}], found ${keys.length} (${keys.join(', ')})`);
    return keys[0];
  };
  return { attachments: byTag('AUTO-7'), pdfYml: byTag('AMAST-3'), comments: byTag('TDC-5'), zephyr: byTag('TDC-4') };
}

// ---- Helpers local to this spec ----

/** An admin call on the run tenant. */
const admin = (request: APIRequestContext, method: CallMethod, urlPath: string, options?: Parameters<typeof tenantAdminCall>[4]) =>
  tenantAdminCall(request, state.tenant, method, urlPath, options);

/** Run issue keys from the snapshot. */
const runIssueKeys = (): string[] => requireSnapshot(state).issueKeys;

/** Attachments of the run (or of one issue), split into the supported and unsupported ones. */
function attachmentsOf(issueKey?: string): { supported: JiraAttachment[]; unsupported: JiraAttachment[] } {
  return splitAttachments(requireSnapshot(state).attachments.filter((attachment) => !issueKey || attachment.key === issueKey));
}

/** Document refs as the ingestion stores them. */
const issueRef = (key: string): string => jiraIssueRef(JIRA_PROJECT, key);
const attachmentRef = (key: string, id: string): string => jiraAttachmentRef(JIRA_PROJECT, key, id);

/** True for a comment chunk. The payload stores chunk_kind as a one-item array (["comment"]), so compare its text. */
const isCommentChunk = (point: { payload?: Record<string, unknown> | null }): boolean => String(point.payload?.chunk_kind) === 'comment';

/** The keyword must not appear in any attachment chunk (used for the unsupported .yml). */
async function expectNoAttachmentChunkWith(mcp: McpClient, tenant: string, keyword: string): Promise<void> {
  expectNoHits(attachmentHitsContaining(await vectorSearch(mcp, tenant, keyword), keyword), keyword);
}

// ---- Tests ----

test.describe('HARBORRAG-1352 Jira -> ingestion E2E', { tag: ['@HARBORRAG-1352', '@e2e', '@jira'] }, () => {
  // On CI a missing Jira setting fails the run; locally the tests skip, so a dev machine without .env stays usable.
  test.beforeAll(() => {
    if (!hasJira && process.env.CI) {
      throw new Error('HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN and HARBORRAG_V2_JIRA_PROJECT_KEY must be set on CI');
    }
  });

  test.beforeEach(() => {
    test.skip(!hasJira, 'HARBORRAG_V2_JIRA_URL, HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN and HARBORRAG_V2_JIRA_PROJECT_KEY must be set in .env');
  });

  test('Step 1 Config loads and every service is healthy', async ({ request }) => {
    const live = await call(request, 'GET', '/healthz', { caller: 'none' });
    expect(live.status()).toBe(200);

    const ready = await call(request, 'GET', '/readyz', { caller: 'none' });
    const body = (await ready.json()) as { status: string; checks: Record<string, string> };
    await expectMatchesSchema(body, 'Readiness');
    expect(ready.status(), `readyz checks ${JSON.stringify(body.checks)}`).toBe(200);
    expect(Object.values(body.checks).every((value) => value === 'ok')).toBe(true);
  });

  test('Step 2 Ingestion goes queued -> running -> succeeded, matching Temporal, for the Jira issues with the seed label', { tag: '@step-2' }, async ({
    request
  }) => {
    skipIfEnvMissing(...TEMPORAL_ENV);
    // The run polls for up to 15 minutes, so this test needs more than the default 30 s timeout.
    test.setTimeout(15 * 60_000 + 60_000);

    // Snapshot first: the checks in steps 3-11 compare against what Jira held before the ingestion started.
    state.snapshot = await snapshotIssuesByLabel(new JiraService(request, jiraBase), JIRA_PROJECT, SEED_LABEL);
    state.roles = findRoles(state.snapshot);
    saveState();

    await ensureProject(request, state.tenant, state.project, `E2E Jira 1352 ${runId}`);
    await ensureConnection(
      request,
      state.tenant,
      state.project,
      PROJECTS_CONNECTION_ID,
      jiraConnectionBody({
        name: PROJECTS_CONNECTION_ID,
        // hasJira guarantees these are set (the tests skip otherwise).
        baseUrl: jiraBase!,
        email: config.atlassian.email!,
        apiToken: config.atlassian.apiToken!,
        projectKey: JIRA_PROJECT,
        issueKeys: runIssueKeys()
      })
    );

    const run = await startIngestion(request, state.tenant, state.project, PROJECTS_CONNECTION_ID);
    state.ingestionId = run.ingestion_id;
    state.statusSeen.push(run.status);

    const { observed, final, current } = await pollUntilTerminal(request, state.tenant, run.ingestion_id, run.status, {
      limitMs: 15 * 60_000,
      onNewStatus: (status) => state.statusSeen.push(status)
    });
    state.finalStatus = current;
    saveState();

    // API path: queued --> running --> succeeded, each seen by the poll in this order.
    expect(state.statusSeen, 'API status path').toEqual(['queued', 'running', 'succeeded']);
    expect(current).toBe('succeeded');

    // Temporal agrees with every observed API status: queued and running show RUNNING (queued may show nothing yet),
    // succeeded shows COMPLETED. All three statuses must have been observed, so each one gets this check.
    expect(new Set(observed.map((pair) => pair.api)), 'the poll observed queued, running and succeeded').toEqual(
      new Set(['queued', 'running', 'succeeded'])
    );
    for (const pair of observed) {
      if (temporalConsistent(pair.api, pair.temporal)) continue;
      // A pair that does not fit is re-read for up to 30 s (see settlePair): Temporal may lag the API.
      const acceptable = await settlePair(request, state.tenant, run.ingestion_id, pair);
      expect(acceptable, `Temporal ${pair.temporal} while the API status is ${pair.api} never settled`).toBe(true);
    }

    // The workflow of this run is the one the API names. The API's run_id is the ingestion ID (not Temporal's
    // execution run ID), so the Temporal run ID is only checked to exist.
    const workflow = await describeSourceWorkflow(request, run.ingestion_id);
    expect(workflow?.workflowId, 'Temporal workflow ID equals the API workflow_id').toBe(final?.workflow_id);
    expect(final?.run_id, 'API run_id is the ingestion ID').toBe(run.ingestion_id);
    expect(workflow?.runId, 'Temporal reports an execution run ID').toBeTruthy();
  });

  // Steps 3-11 each skip themselves when step 2 did not succeed.
  // Soft assertions here: the checks in this step are independent, so one run reports all of them.
  test('Step 3 Run detail and documents: unsupported file is skipped, every supported file succeeds', { tag: '@step-3' }, async ({
    request
  }) => {
    test.skip(!state.ingestionId || state.finalStatus !== 'succeeded', 'step 2 must succeed first');

    const detail: IngestionDetail = await getIngestion(request, state.tenant, state.ingestionId!);
    await expectMatchesSchema(detail, 'IngestionOut');

    // Documents: one per Jira issue plus one per supported attachment. Unsupported attachments must have no document.
    const { supported, unsupported } = attachmentsOf();
    expect.soft(unsupported.length, 'the run must include an unsupported attachment').toBeGreaterThan(0);

    const documents = await listAllIngestionDocuments(request, state.tenant, state.ingestionId!);
    const refs = documents.map((doc) => doc.document_ref).sort();
    expect.soft(refs).toEqual([...runIssueKeys().map(issueRef), ...supported.map((a) => attachmentRef(a.key, a.id))].sort());
    for (const attachment of unsupported) {
      const ref = attachmentRef(attachment.key, attachment.id);
      expect.soft(refs, `${ref} must not be a document`).not.toContain(ref);
    }
    for (const doc of documents) expect.soft(doc.status, `${doc.document_ref} status`).toBe('succeeded');

    // Counters. Local runs count a file dropped by allowed_extensions at discovery: the connector reports it with
    // reason unsupported_extension, and it lands in counters.skipped (and in skipped_by_reason on the task summary,
    // which the API does not return). The Jira connector does not report that skip yet, so this check fails until it does.
    // The documented invariant holds either way: processed + skipped + failed = discovered.
    const { counters } = detail;
    expect.soft(counters.failed, 'no failed items').toBe(0);
    expect.soft(counters.skipped, 'the unsupported attachment must be counted as skipped').toBeGreaterThanOrEqual(1);
    expect.soft(counters.processed, 'processed = the issues and the supported attachments').toBe(runIssueKeys().length + supported.length);
    expect
      .soft(counters.processed + counters.skipped + counters.failed, 'processed + skipped + failed = discovered')
      .toBe(counters.discovered);

    // The events endpoint answers with a text event stream (id:/event:/data: lines), not a JSON body.
    // Events carry run and stage counters only (no file names), so check the terminal event and its counters.
    const events = await admin(request, 'GET', `/v1/admin/ingestions/${state.ingestionId}/events`);
    expect.soft(events.status()).toBe(200);
    const completed = parseSse(await events.text()).filter((event) => event.event === 'run.completed');
    expect.soft(completed.length, 'the stream must hold exactly one run.completed event').toBe(1);
    const finishReason = completed.length === 1 ? (JSON.parse(completed[0].data) as { finish_reason?: string }).finish_reason : undefined;
    expect.soft(finishReason, 'run.completed must carry finish_reason succeeded').toBe('succeeded');
  });

  test('Step 4 Qdrant chunks carry the Jira metadata, equal to the values in the run snapshot', { tag: '@step-4' }, async () => {
    skipIfEnvMissing('QDRANT_URL');
    test.skip(state.finalStatus !== 'succeeded', 'step 2 must succeed first');

    const collection = `harborrag_${state.tenant}_evidence`;
    const points = await scrollAll(collection, { must: [{ key: 'connector_type', match: { value: 'jira' } }] });
    expect(points.length, 'Qdrant must hold Jira chunks for this tenant').toBeGreaterThan(0);

    // Issue chunks carry issue_key and project_key. Attachment chunks carry document_kind 'attachment',
    // their file name in document_title and the parent issue in parent_source_item_id.
    const attachmentPoints = points.filter((point) => point.payload?.document_kind === 'attachment');
    const issuePoints = points.filter((point) => point.payload?.document_kind !== 'attachment');

    const issueKeys = new Set(issuePoints.map((point) => String(point.payload?.issue_key)));
    expect([...issueKeys].sort()).toEqual([...runIssueKeys()].sort());

    for (const point of issuePoints) {
      expect(point.payload?.project_key).toBe(JIRA_PROJECT);
    }
    // Every Jira chunk: identity, document and graph keys are filled, and the text is not empty.
    // The document kind is jira_issue for an issue chunk and attachment for an attachment chunk.
    const chunkIds = new Set<unknown>();
    const sourceScopes = new Set<unknown>();
    for (const point of points) {
      const payload = point.payload ?? {};
      const label = `chunk ${String(payload.chunk_id)}`;
      for (const field of [
        'chunk_id',
        'document_id',
        'document_version_id',
        'source_scope_id',
        'graph_chunk_node_key',
        'graph_source_node_key',
        'content',
        'content_hash'
      ]) {
        expect(isFilled(payload[field]), `${label} ${field} is filled`).toBe(true);
      }
      expect(['jira_issue', 'attachment'], `${label} document_kind`).toContain(payload.document_kind);
      chunkIds.add(payload.chunk_id);
      sourceScopes.add(payload.source_scope_id);
    }
    expect(chunkIds.size, 'chunk_id is unique per point').toBe(points.length);
    expect(sourceScopes.size, 'every Jira chunk of the run has one source_scope_id').toBe(1);

    // Every supported Jira attachment (issue key | file name) must have chunks in Qdrant, and no other attachment.
    const { supported } = attachmentsOf();
    const expectedPairs = [...new Set(supported.map((attachment) => `${attachment.key}|${attachment.filename}`))].sort();
    const qdrantPairs = [
      ...new Set(
        attachmentPoints.map(
          (point) => `${String(point.payload?.parent_source_item_id).split('/').pop()}|${String(point.payload?.document_title)}`
        )
      )
    ].sort();
    expect(qdrantPairs, 'Qdrant attachment chunks equal the supported Jira attachments of the run').toEqual(expectedPairs);

    // Compare the issue body chunk with the issue as the snapshot saw it. A comment chunk (chunk_kind 'comment')
    // carries the comment's own created_at and last_modified, so comment chunks are compared with the comments below.
    // Attachments are checked above (attachment chunks); comment nodes are counted in step 5.
    const snapshot = requireSnapshot(state);
    for (const key of runIssueKeys()) {
      const body = issuePoints.find((point) => point.payload?.issue_key === key && !isCommentChunk(point));
      expect(body, `${key} has an issue body chunk`).toBeDefined();
      if (!body) continue;

      const issue = snapshot.issues[key];
      expect(body.payload?.item_type, `${key} issue_type`).toBe(issue.issuetype.name);
      expect(jiraTimeMs(String(body.payload?.created_at)), `${key} created_at`).toBe(jiraTimeMs(issue.created));
      expect(jiraTimeMs(String(body.payload?.last_modified)), `${key} last_modified`).toBe(jiraTimeMs(issue.updated));
      expect(body.payload?.status, `${key} status`).toBe(issue.status.name);
      expect(body.payload?.priority ?? null, `${key} priority`).toBe(issue.priority?.name ?? null);
      expect(body.payload?.assignee ?? null, `${key} assignee`).toBe(issue.assignee?.displayName ?? null);
      expect(body.payload?.reporter ?? null, `${key} reporter`).toBe(issue.reporter?.displayName ?? null);
      expect(body.payload?.creator ?? null, `${key} creator`).toBe(issue.creator?.displayName ?? null);
      expect(body.payload?.project_name ?? null, `${key} project_name`).toBe(issue.project.name);
      expect(body.payload?.document_kind, `${key} document_kind`).toBe('jira_issue');
      expect([...((body.payload?.labels as string[]) ?? [])].sort(), `${key} labels`).toEqual([...issue.labels].sort());

      // Comments: one comment chunk per Jira comment, with the comment's created and last_modified times.
      const commentChunks = issuePoints.filter((point) => point.payload?.issue_key === key && isCommentChunk(point));
      const stored = commentChunks.map((point) => [jiraTimeMs(String(point.payload?.created_at)), jiraTimeMs(String(point.payload?.last_modified))]);
      const expected = issue.comment.comments.map((comment) => [jiraTimeMs(comment.created), jiraTimeMs(comment.updated)]);
      expect(stored.sort(), `${key} comment chunks (created, last_modified) equal the Jira comments`).toEqual(expected.sort());
    }
  });

  test('Step 5 FalkorDB graph: project, issue, attachment chunks and comment nodes match the run snapshot', { tag: '@step-5' }, async () => {
    skipIfEnvMissing('QDRANT_URL');
    test.skip(state.finalStatus !== 'succeeded', 'step 2 must succeed first');

    const graphName = await graphDataReader.resolveGraphNameForTenant(state.tenant);
    state.graph = graphName;
    saveState();
    expect(graphName, 'the run tenant must have a FalkorDB graph').toBeTruthy();

    // Graph model (verified against the live graph): nodes carry entity_type and logical_id. The Cypher is in
    // GraphSearchConfig.ts (ingestedGraphQuery); this spec only passes the Jira names.
    //   project    = entity_type 'jira_project', logical_id '<project key>'
    //   issue      = entity_type 'jira_issue', logical_id '<project key>-xxxx', -[:HAS_VERSION]-> document version
    //   comment    = entity_type 'comment', reached from the issue's version via -[:CONTAINS]->
    //   attachment = 'jira_attachment', -[:HAS_ATTACHMENT]- from the issue, -[:HAS_VERSION]-> version -[:HAS_CHUNK]-> chunk
    const graph = new IngestionGraphReader(graphName!);
    expect(await graph.countEntity('jira_project', JIRA_PROJECT)).toBe(1);

    expect(await graph.logicalIds('jira_issue'), 'graph issues equal the Jira issues with the seed label').toEqual([...runIssueKeys()].sort());

    // Edges: project -CONTAINS-> issue, issue -HAS_VERSION-> version (exactly one per issue),
    // issue -HAS_ATTACHMENT-> attachment (as many as the supported Jira attachments of that issue).
    expect(await graph.countContained('jira_project', JIRA_PROJECT, 'jira_issue'), 'the project CONTAINS every run issue').toBe(
      runIssueKeys().length
    );

    expect(await graph.edgeCountLabels('jira_issue', 'HAS_VERSION'), 'each issue has exactly one HAS_VERSION edge').toEqual(
      runIssueKeys().map((key) => `${key}:1`).sort()
    );

    const { supported } = attachmentsOf();
    expect(await graph.edgeCountLabels('jira_issue', 'HAS_ATTACHMENT'), 'HAS_ATTACHMENT edges equal the supported Jira attachments per issue').toEqual(
      runIssueKeys().map((key) => `${key}:${supported.filter((attachment) => attachment.key === key).length}`).sort()
    );

    // Every graph attachment has a version, and that version has at least one chunk.
    const chunksPerAttachment = await graph.chunksPerDocument('jira_issue', 'HAS_ATTACHMENT');
    expect(chunksPerAttachment.length, 'one graph attachment per supported Jira attachment').toBe(supported.length);
    expect(chunksPerAttachment.filter((chunks) => chunks === 0).length, 'every attachment version has at least one chunk').toBe(0);

    const jiraComments = requireSnapshot(state).issues[commentsIssue()].comment.total;
    expect(await graph.countVersionChildren('jira_issue', commentsIssue(), 'comment'), `one comment node per comment on ${commentsIssue()}`).toBe(
      jiraComments
    );

    // One chunk node per Qdrant point of the run tenant.
    const points = await scrollAll(`harborrag_${state.tenant}_evidence`, { must: [{ key: 'connector_type', match: { value: 'jira' } }] });
    expect(await graph.countChunks(), 'chunk nodes equal the Qdrant points of the run').toBe(points.length);

    // Each point's graph keys name the node it belongs to. graph_chunk_node_key is the chunk node whose logical_id is the
    // chunk_id; graph_source_node_key is the document node that holds the chunk's version (the issue, or the attachment).
    const chunkNodes = await graph.chunkIdByNodeKey();
    const sourceNodes = await graph.sourceNodesByKey(['jira_issue', 'jira_attachment']);
    for (const point of points) {
      const payload = point.payload ?? {};
      const chunkId = String(payload.chunk_id);
      expect(chunkNodes.get(String(payload.graph_chunk_node_key)), `chunk ${chunkId} graph_chunk_node_key names its own chunk node`).toBe(chunkId);

      const isAttachment = payload.document_kind === 'attachment';
      const source = sourceNodes.get(String(payload.graph_source_node_key));
      expect(source?.entity, `chunk ${chunkId} graph_source_node_key names a ${isAttachment ? 'attachment' : 'issue'} node`).toBe(
        isAttachment ? 'jira_attachment' : 'jira_issue'
      );
      if (!isAttachment) {
        expect(source?.logical, `chunk ${chunkId} graph_source_node_key is its issue`).toBe(payload.issue_key);
      }
    }
  });

  // Attachments entry: one entry per supported attachment of the attachments issue with its id, title (file name) and success
  // (its ingestion document succeeded). Ids and titles come from the snapshot; success from the ingestion documents.
  test('Step 8 attachments entry lists the 15 supported files of the attachments issue with id, title and success', { tag: '@step-8' }, async ({
    request
  }) => {
    test.skip(state.finalStatus !== 'succeeded', 'step 2 must succeed first');

    const { supported } = attachmentsOf(attachmentsIssue());
    const statusByRef = new Map(
      (await listAllIngestionDocuments(request, state.tenant, state.ingestionId!)).map((doc) => [doc.document_ref, doc.status])
    );
    const entries = supported.map((attachment) => ({
      id: attachment.id,
      title: attachment.filename,
      success: statusByRef.get(attachmentRef(attachment.key, attachment.id)) === 'succeeded'
    }));

    // The Jira attachments must be the fixture this spec knows (the keyword checks depend on the file names).
    expect(entries.map((entry) => entry.title).sort(), `${attachmentsIssue()} supported files`).toEqual(
      SUPPORTED_ATTACHMENTS.map((attachment) => attachment.file).sort()
    );
    expect(entries).toHaveLength(SUPPORTED_ATTACHMENT_COUNT);
    for (const entry of entries) {
      expect(entry.id, `${entry.title} id`).toBeTruthy();
      expect(entry.success, `${entry.title} success`).toBe(true);
    }
  });

  // MCP checks: the MCP reader key is bound to one tenant, so it must match the run tenant.
  test.describe('MCP checks (steps 6-11)', { tag: '@mcp' }, () => {
    let mcpContext: APIRequestContext | undefined;
    let mcp: McpClient | undefined;

    test.beforeAll(async () => {
      // A missing setting is reported by beforeEach below (skip locally, fail on CI).
      if (missingEnv(...MCP_ENV).length > 0) return;
      mcpContext = await playwrightRequest.newContext();
      mcp = new McpClient(mcpContext, config.mcp.url, config.mcp.readerKey ?? '');
      await mcp.initialize();
    });

    test.afterAll(async () => {
      await mcpContext?.dispose();
    });

    test.beforeEach(() => {
      skipIfEnvMissing(...MCP_ENV);
      test.skip(state.finalStatus !== 'succeeded', 'step 2 must succeed first');
    });

    test('Step 6 vector_search finds the the Zephyr issue chunk for "Zephyr-Alpha-7731 SSO token"', async () => {
      const hits = JSON.stringify(await vectorSearch(mcp!, state.tenant, ZEPHYR_QUERY));
      expect(hits, `the top results must mention ${zephyrIssue()}`).toContain(zephyrIssue());
      expect(hits).toContain(ZEPHYR_KEYWORD);
    });

    test('Step 7 each comment keyword is found under the comments issue', async () => {
      for (const keyword of COMMENT_KEYWORDS) {
        const hits = JSON.stringify(await vectorSearch(mcp!, state.tenant, keyword));
        expect(hits, `${keyword} must return ${commentsIssue()}`).toContain(commentsIssue());
        expect(hits).toContain(keyword);
      }
    });

    test('Step 8 keyword search: each attachment keyword of the attachments issue is found, the unsupported file keywords are not', async () => {
      for (const attachment of SUPPORTED_ATTACHMENTS) {
        for (const keyword of attachment.keywords) {
          const hits = JSON.stringify(await vectorSearch(mcp!, state.tenant, keyword));
          expect(hits, `${keyword} (${attachment.file}) must return ${attachmentsIssue()}`).toContain(attachmentsIssue());
          expect(hits).toContain(keyword);
        }
      }
      // The unsupported keywords may appear in the the attachments issue issue text (the description table), but no
      // attachment chunk may carry them: the .yml must not be ingested.
      for (const keyword of UNSUPPORTED_KEYWORDS) {
        await expectNoAttachmentChunkWith(mcp!, state.tenant, keyword);
      }
    });

    // the PDF and YAML issue has one supported PDF and one unsupported YAML.
    test('Step 9 the PDF and YAML issue: issue text and the PDF are searchable, the .yml is neither listed nor searchable', async ({ request }) => {
      const attachments = requireSnapshot(state).issues[pdfYmlIssue()]?.attachment ?? [];
      const pdf = attachments.find((attachment) => attachment.filename === PDF_FILE);
      const yml = attachments.find((attachment) => attachment.filename === YML_FILE);
      expect.soft(pdf, `${pdfYmlIssue()} must carry the supported PDF`).toBeDefined();
      expect.soft(yml, `${pdfYmlIssue()} must carry the unsupported YAML`).toBeDefined();
      if (!pdf || !yml) return; // the failed expectations above already report the missing file

      // Documents: the issue and the PDF have rows, the YAML has none.
      const refs = (await listAllIngestionDocuments(request, state.tenant, state.ingestionId!)).map((doc) => doc.document_ref);
      expect(refs).toContain(issueRef(pdfYmlIssue()));
      expect(refs).toContain(attachmentRef(pdfYmlIssue(), pdf.id));
      expect(refs, 'the YAML must have no document row').not.toContain(attachmentRef(pdfYmlIssue(), yml.id));

      // Search: the issue text is found under the PDF and YAML issue; the PDF keyword is an attachment chunk of the PDF and YAML issue.
      expect(JSON.stringify(await vectorSearch(mcp!, state.tenant, ISSUE_TEXT_KEYWORD)), 'the the PDF and YAML issue issue text must be searchable').toContain(
        pdfYmlIssue()
      );
      // The same PDF is also attached to the attachments issue, so filter by parent to see the the PDF and YAML issue copy in the top results.
      const pdfResult = await vectorSearch(mcp!, state.tenant, PDF_KEYWORD, { parent_source_item_id: issueRef(pdfYmlIssue()) });
      expect(
        attachmentHitsContaining(pdfResult, PDF_KEYWORD, pdfYmlIssue()),
        `the PDF keyword must be an attachment chunk of ${pdfYmlIssue()}`
      ).not.toEqual([]);
      for (const keyword of UNSUPPORTED_KEYWORDS) {
        await expectNoAttachmentChunkWith(mcp!, state.tenant, keyword);
      }
    });

    // Step 10: list_sources shows the Jira source, and list_documents holds the run's documents (one per issue, one per
    // supported attachment), the same documents the ingestion API lists.
    test('Step 10 list_sources shows the Jira source; list_documents equals the ingestion documents', async ({ request }) => {
      const { sources, complete: sourcesComplete } = await listSources(mcp!, state.tenant);
      expect(sourcesComplete, 'list_sources must be complete').toBe(true);
      const jiraSources = sources.filter((source) => source.connector_type === 'jira');
      expect(jiraSources.length, 'one Jira source for the run').toBe(1);
      expect(jiraSources[0].ingestion_state).toBe('COMPLETED');
      expect(jiraSources[0].last_successful_ingestion_at, 'freshness: last successful ingestion').toBeTruthy();

      const { supported } = attachmentsOf();
      const expectedDocuments = runIssueKeys().length + supported.length;
      expect(jiraSources[0].active_document_count, 'source document count = issues + supported attachments').toBe(expectedDocuments);

      const { documents, complete: documentsComplete } = await listDocuments(mcp!, state.tenant);
      expect(documentsComplete, 'list_documents must be complete').toBe(true);
      expect(documents.length).toBe(expectedDocuments);
      expect(documents.every((doc) => doc.connector_type === 'jira')).toBe(true);

      const ingestionDocs = await listAllIngestionDocuments(request, state.tenant, state.ingestionId!);
      expect(documents.map((doc) => doc.document_id).sort(), 'list_documents ids equal the ingestion documents').toEqual(
        ingestionDocs.map((doc) => doc.document_id).sort()
      );
      const issueDocs = ingestionDocs.filter((doc) => !doc.document_ref.includes('/attachments/'));
      expect(issueDocs.length, 'one document per issue').toBe(runIssueKeys().length);
    });

    // Step 11: describe_graph lists the relations; graph_triplet_search returns the has_attachment triplets of the attachments issue
    // (one per supported attachment, all in this run's source scope) and the triplets of the comments issue.
    test('Step 11 describe_graph, has_attachment triplets of the attachments issue and triplets of the comments issue', async () => {
      const relations = await graphRelationTypes(mcp!);
      expect(relations, 'relation types').toEqual(expect.arrayContaining(['has_attachment', 'has_version', 'has_chunk', 'contains']));

      const hits = JSON.stringify(await vectorSearch(mcp!, state.tenant, COMMENT_KEYWORDS[0]));
      expect(hits, `${COMMENT_KEYWORDS[0]} must return ${commentsIssue()}`).toContain(commentsIssue());

      const { sources } = await listSources(mcp!, state.tenant);
      const scope = sources.find((source) => source.connector_type === 'jira')!.source_id;

      const attachments = await graphTriplets(mcp!, state.tenant, attachmentsIssue(), 'has_attachment');
      expect(attachments.outcome).toBe('matched');
      const { supported } = attachmentsOf(attachmentsIssue());
      expect(
        attachments.triplets.map((triplet) => triplet.object.title).sort(),
        `${attachmentsIssue()} has_attachment objects equal its supported attachments`
      ).toEqual(supported.map((attachment) => attachment.filename).sort());
      for (const triplet of attachments.triplets) {
        expect(triplet.object.entity_type).toBe('jira_attachment');
        expect(triplet.subject.source_scope_id, 'triplet belongs to the run source').toBe(scope);
      }

      const issue = await graphTriplets(mcp!, state.tenant, commentsIssue());
      expect(issue.outcome).toBe('matched');
      expect(issue.triplets.map((triplet) => triplet.predicate), `${commentsIssue()} active triplets`).toContain('has_version');
      for (const triplet of issue.triplets) {
        expect(triplet.subject.source_scope_id, 'triplet belongs to the run source').toBe(scope);
      }
    });
  });
});
