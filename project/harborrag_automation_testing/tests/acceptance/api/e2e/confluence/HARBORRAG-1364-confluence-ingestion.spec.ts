// HARBORRAG-1364 (E2E-FLOW-CONF-01): Confluence -> ingestion (queued -> running -> succeeded) -> pages, comments,
// attachments of every type and graph edges are retrievable; unsupported attachments are skipped.
//
// Data: the rich test page is "Confluence page contains 15 supported files and 1 unsupported file" in the configured
// Confluence space. Its attachments: 15 supported files (TXT, HTML, EPUB, JPEG, MD, PDF, DOC, PNG, XLSX, DOCX, JPG, CSV, ODT,
// MARKDOWN, PPTX) and 1 unsupported .yml. The ticket's AHI page IDs do not exist any more; the run uses the four pages
// below. All four carry the label auto-e2e-confluence-harborrag-1364, and the connection ingests only labelled pages.
//
// Steps run in order and share one run state (one tenant per run). Step 2 snapshots the Confluence pages (version,
// labels, ancestors, comments, attachments) before the ingestion starts; steps 3-12 compare against that snapshot.
//
// Run: one worker, one run id. Steps 3-12 read the run state file, so a single step run with -g needs the same
// HARBORRAG_E2E_RUN_ID as the step 2 run (otherwise it skips).
//
// Environment (names only; values stay in .env):
//   HARBORRAG_V2_CONFLUENCE_URL             site with the /wiki context, must be https://<site>.atlassian.net/wiki
//   HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN   Confluence read access (shared with Jira specs)
//   TEMPORAL_UI_URL, HARBORRAG_TEMPORAL_NAMESPACE   step 2 (and every later step) skips without them
//   QDRANT_URL                              steps 4-5 skip without it
//   HARBORRAG_MCP_URL, HARBORRAG_MCP_READER_KEY     steps 6-12 skip without them (key of the content tenant)
//   CI                                      when set, a missing setting fails the run instead of skipping
//
// Field names used here are the ones the backend writes (packages/harborrag-adapters/.../confluence/normalization/page.py
// provenance.extra: page_id, page_version, space_key, labels, ancestor_ids, body_representation, document_version_id)
// and the graph entity types of harborrag_core GraphEntityType (confluence_space, confluence_page, confluence_attachment,
// comment, chunk). Not confirmed against a live run yet:
//   - attachment chunks carry document_title = file name and the parent page in parent_source_item_id (as Jira does)
//   - the logical_id of a confluence_page node is the page ID, and of a confluence_attachment node the attachment ID
//   - the keywords of the 15 supported files are the ones of the Jira attachments issue (same file names, assumed same content)
//   - the edge list of E2E-CONF-05 is not in the ticket body; step 12 checks only parent_of and the row keyword
// Not checked, because the backend does not write them to Qdrant or the graph (see the review): author, children,
// depth, comments in the Qdrant payload. The audit log entry of step 5 of the ticket has no reader in src/ yet.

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
import { IngestionGraphReader } from '../../../../../src/services/falkor/IngestionGraphReader';
import { graphDataReader } from '../../../../../src/services/falkor/GraphDataReader';
import { AtlassianClient } from '../../../../../src/services/atlassian/AtlassianClient';
import { ConfluenceService } from '../../../../../src/services/atlassian/ConfluenceService';
import { confluenceConnectionBody } from '../../../../../src/services/atlassian/ConfluenceConnection';
import { splitConfluenceAttachments, type ConfluenceAttachment } from '../../../../../src/services/atlassian/ConfluenceAttachments';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { graphRelationTypes, graphTriplets, listDocuments, listSources } from '../../../../../src/services/mcp/McpReaders';
import { hitsOf, vectorSearch } from '../../../../../src/services/mcp/McpVectorSearch';
import { scrollAll } from '../../../../../src/services/qdrant/QdrantScroll';
import { parseSse } from '../../../../../src/utils/sse-events';
import { describeSourceWorkflow } from '../../../../../src/services/temporal/TemporalWorkflows';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { expectNoAttachmentChunkWith as expectNoHits, isFilled } from '../../../../../src/e2e/assertions';

// ---- Fixture data (ticket HARBORRAG-1364, rich page in the configured space) ----

const CONNECTION_ID = 'confluence-main';
/** Label on every page the run uses; the connection ingests only pages that carry it. */
const E2E_LABEL = 'auto-e2e-confluence-harborrag-1364';
const CONFLUENCE_SPACE = config.atlassian.confluenceSpaceKey ?? '';

/** Titles of the four run pages. Their IDs are found by label and title in step 2 (discoverRunPages). */
const RICH_TITLE = 'Confluence page contains 15 supported files and 1 unsupported file';
const CHILD_TITLE = 'Graph edge QA - child page';
const COMMENTS_TITLE = 'Report export failure';
const SSO_TITLE = 'SSO login timeout';

const ZEPHYR_QUERY = 'Zephyr-Alpha-7731 SSO token';
const ZEPHYR_KEYWORD = 'Zephyr-Alpha-7731';
const COMMENT_KEYWORDS = ['Comment-Kestrel-1001', 'Comment-Kestrel-1002'];
const PAGE_KEYWORD = 'Cormorant-Eta-2208';
const ROW_KEYWORD = 'Row-Falcon-4003';
const UNSUPPORTED_FILE = 'AUTO_LOC_Test_YML_LOC-YML-KEY-6A5B4C.yml';
const UNSUPPORTED_KEYWORDS = ['LOC-YML-KEY-6A5B4C', 'LOC-YML-NEW-1D2E3F'];

/** The 15 supported attachments of the rich page and the two keywords each file carries in its content. */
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

const confluenceUrl = config.atlassian.confluenceUrl;
const hasConfluence = Boolean(confluenceUrl && config.atlassian.email && config.atlassian.apiToken);
const TEMPORAL_ENV = ['TEMPORAL_UI_URL', 'HARBORRAG_TEMPORAL_NAMESPACE'];
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

// One run = one content tenant and one graph tenant, both unique per run.
type PageSnapshot = {
  id: string;
  title: string;
  version: number;
  spaceKey: string;
  spaceId: string;
  author: string | null;
  createdAt: string;
  updatedAt: string;
  labels: string[];
  ancestorIds: string[];
  commentCount: number;
  commentAuthors: string[];
  attachments: ConfluenceAttachment[];
};

/** IDs of the run pages, found by label and title in step 2. */
type RunRoles = { rich: string; child: string; comments: string; sso: string };

type ConfState = {
  tenant: string;
  project: string;
  graphTenant: string;
  graphProject: string;
  snapshot?: PageSnapshot[];
  roles?: RunRoles;
  ingestionId?: string;
  finalStatus?: string;
  statusSeen: string[];
  graphIngestionId?: string;
};

const { runId, state, save: saveState } = createRunContext<ConfState>('e2e-confluence-1364', (id) => ({
  tenant: `e2e_conf_f01_${id}`,
  project: `e2e-conf-f01-${id}`,
  graphTenant: `e2e_conf_f01g_${id}`,
  graphProject: `e2e-conf-f01g-${id}`,
  statusSeen: []
}));

const requireRoles = (): RunRoles => requireStored(state.roles, 'No run pages: step 2 must find them first');
const richPage = (): string => requireRoles().rich;
const childPage = (): string => requireRoles().child;
const commentsPage = (): string => requireRoles().comments;
const ssoPage = (): string => requireRoles().sso;
const runPageIds = (): string[] => [richPage(), childPage(), commentsPage(), ssoPage()];
/** Step 3 and 4 expect one document per run page plus one per supported attachment. */
const expectedDocuments = (): number => runPageIds().length + SUPPORTED_ATTACHMENT_COUNT;

/** Finds the run pages: the pages with the run label in the space, one per role title. */
async function discoverRunPages(request: APIRequestContext): Promise<RunRoles> {
  const cql = `label = "${E2E_LABEL}" and space = "${CONFLUENCE_SPACE}" and type = page`;
  const found = (await new ConfluenceService(request).searchContent(cql, { limit: 50 })).results;
  if (found.length !== 4) throw new Error(`expected 4 pages with label ${E2E_LABEL} in ${CONFLUENCE_SPACE}, found ${found.length}`);
  const idOf = (title: string): string => {
    const hits = found.filter((page) => page.title === title);
    if (hits.length !== 1) throw new Error(`expected one page titled "${title}", found ${hits.length}`);
    return String(hits[0].id);
  };
  return { rich: idOf(RICH_TITLE), child: idOf(CHILD_TITLE), comments: idOf(COMMENTS_TITLE), sso: idOf(SSO_TITLE) };
}

// ---- Helpers local to this spec ----

const admin = (request: APIRequestContext, tenant: string, method: CallMethod, urlPath: string, options?: Parameters<typeof tenantAdminCall>[4]) =>
  tenantAdminCall(request, tenant, method, urlPath, options);

const requireSnapshot = (): PageSnapshot[] => requireStored(state.snapshot, 'No run snapshot: step 2 must store one first');

function snapshotOf(pageId: string): PageSnapshot {
  const page = requireSnapshot().find((p) => p.id === pageId);
  if (!page) throw new Error(`page ${pageId} is not in the run snapshot`);
  return page;
}

/** The attachments of the run's pages, split into the supported and the unsupported ones. */
function attachmentsOfRun(): { supported: ConfluenceAttachment[]; unsupported: ConfluenceAttachment[] } {
  return splitConfluenceAttachments(requireSnapshot().flatMap((page) => page.attachments));
}

/** Reads one page, its labels, ancestors, comments and attachments from Confluence (the state the snapshot records). */
async function readPage(request: APIRequestContext, pageId: string): Promise<PageSnapshot> {
  const base = confluenceUrl!.replace(/\/$/, '');
  const client = new AtlassianClient(request);
  const page = await client.json<{
    id: string;
    title: string;
    version?: { number?: number; when?: string };
    space?: { key?: string; id?: number | string };
    history?: { createdDate?: string; createdBy?: { displayName?: string } };
    metadata?: { labels?: { results?: Array<{ name: string }> } };
    ancestors?: Array<{ id: string }>;
  }>(
    await client.get(`${base}/rest/api/content/${pageId}`, { expand: 'version,space,history.createdBy,metadata.labels,ancestors' }),
    `page ${pageId}`
  );
  const comments = await client.json<{ size?: number; results: Array<{ history?: { createdBy?: { displayName?: string } } }> }>(
    await client.get(`${base}/rest/api/content/${pageId}/child/comment`, { limit: 250, depth: "all", expand: "history.createdBy" }),
    `comments of ${pageId}`
  );
  const attachments = await client.json<{
    results: Array<{ id: string; title: string; metadata?: { mediaType?: string }; extensions?: { fileSize?: number }; version?: { number?: number } }>;
  }>(await client.get(`${base}/rest/api/content/${pageId}/child/attachment`, { limit: 250 }), `attachments of ${pageId}`);
  return {
    id: pageId,
    title: page.title,
    version: page.version?.number ?? 0,
    spaceKey: page.space?.key ?? '',
    spaceId: String(page.space?.id ?? ''),
    // The backend stores the creator's display name, else the last editor's (mappers.py _author); here the creator.
    author: page.history?.createdBy?.displayName ?? null,
    createdAt: page.history?.createdDate ?? '',
    updatedAt: page.version?.when ?? '',
    labels: (page.metadata?.labels?.results ?? []).map((label) => label.name).sort(),
    ancestorIds: (page.ancestors ?? []).map((ancestor) => String(ancestor.id)),
    commentCount: comments.results.length,
    commentAuthors: comments.results.map((comment) => comment.history?.createdBy?.displayName ?? '').filter((name) => name !== ''),
    attachments: attachments.results.map((a) => ({
      id: a.id,
      title: a.title,
      mediaType: a.metadata?.mediaType ?? '',
      fileSize: a.extensions?.fileSize ?? 0,
      version: a.version?.number ?? 0
    }))
  };
}

/** The attachment ID that a Qdrant or graph node names: Confluence attachments are keyed by their numeric ID. */
const attachmentIdOf = (attachment: ConfluenceAttachment): string => String(attachment.id);

/** The parent reference of a Confluence page in Qdrant and the graph: confluence://<space>/<page id>. */
const pageRef = (pageId: string): string => `confluence://${CONFLUENCE_SPACE}/${pageId}`;

/**
 * Hits that are Confluence attachment chunks (source_item_id confluence://<space>/<page>/attachments/att<id>) and carry
 * the keyword. The shared attachmentHitsContaining matches Jira source ids only, so Confluence uses this one.
 */
const CONFLUENCE_ATTACHMENT_SOURCE = /"source_item_id":"confluence:\/\/[A-Z]+\/\d+\/attachments\/att\d+"/;
function confluenceAttachmentHits(result: Record<string, unknown>, keyword: string): string[] {
  return hitsOf(result)
    .map((hit) => JSON.stringify(hit))
    .filter((text) => CONFLUENCE_ATTACHMENT_SOURCE.test(text) && text.includes(keyword));
}

/** The keyword must not appear in any attachment chunk (used for the unsupported .yml). */
async function expectNoAttachmentChunkWith(mcp: McpClient, tenant: string, keyword: string): Promise<void> {
  expectNoHits(confluenceAttachmentHits(await vectorSearch(mcp, tenant, keyword), keyword), keyword, { soft: true });
}

// ---- Tests ----

// Not serial: a failing step does not skip the others. Every step reads the run state written by step 2, so the file
// must run on one worker (tests then run in file order). The guard below stops a run on more workers.
test.describe('HARBORRAG-1364 Confluence -> ingestion E2E', { tag: ['@HARBORRAG-1364', '@e2e', '@confluence'] }, () => {
  let mcpContext: APIRequestContext | undefined;
  let mcp: McpClient | undefined;

  test.beforeAll(async () => {
    if (test.info().config.workers !== 1) {
      throw new Error('Run this spec with --workers=1: its steps share one run state file');
    }
    if (!hasConfluence && process.env.CI) {
      throw new Error('HARBORRAG_V2_CONFLUENCE_URL, HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN must be set on CI');
    }
    if (missingEnv(...MCP_ENV).length === 0) {
      mcpContext = await playwrightRequest.newContext();
      mcp = new McpClient(mcpContext, config.mcp.url, config.mcp.readerKey ?? '');
      await mcp.initialize();
    }
  });

  test.afterAll(async () => {
    await mcpContext?.dispose();
  });

  test.beforeEach(() => {
    test.skip(!hasConfluence, 'HARBORRAG_V2_CONFLUENCE_URL, HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN must be set in .env');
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

  test('Step 2 Ingestion goes queued -> running -> succeeded, matching Temporal, for the run pages', { tag: '@step-2' }, async ({ request }) => {
    skipIfEnvMissing(...TEMPORAL_ENV);
    test.setTimeout(15 * 60_000 + 60_000);

    // Snapshot first: the checks in steps 3-12 compare against what Confluence held before the ingestion started.
    state.roles = await discoverRunPages(request);
    saveState();
    state.snapshot = [];
    for (const pageId of runPageIds()) state.snapshot.push(await readPage(request, pageId));
    expect(state.snapshot.map((page) => page.spaceKey), 'every run page is in the configured space').toEqual(runPageIds().map(() => CONFLUENCE_SPACE));
    expect(snapshotOf(richPage()).labels, 'the rich page carries the run label').toContain(E2E_LABEL);
    saveState();

    await ensureProject(request, state.tenant, state.project, `E2E Confluence 1364 ${runId}`);
    await ensureConnection(
      request,
      state.tenant,
      state.project,
      CONNECTION_ID,
      confluenceConnectionBody({
        name: CONNECTION_ID,
        baseUrl: confluenceUrl!,
        email: config.atlassian.email!,
        apiToken: config.atlassian.apiToken!,
        spaceKey: CONFLUENCE_SPACE,
        includeLabels: [E2E_LABEL]
      })
    );

    const run = await startIngestion(request, state.tenant, state.project, CONNECTION_ID);
    state.ingestionId = run.ingestion_id;
    state.statusSeen.push(run.status);

    const { observed, final, current } = await pollUntilTerminal(request, state.tenant, run.ingestion_id, run.status, {
      limitMs: 15 * 60_000,
      onNewStatus: (status) => state.statusSeen.push(status)
    });
    state.finalStatus = current;
    saveState();

    expect(state.statusSeen, 'API status path').toEqual(['queued', 'running', 'succeeded']);
    expect(current).toBe('succeeded');

    expect(new Set(observed.map((pair) => pair.api)), 'the poll observed queued, running and succeeded').toEqual(
      new Set(['queued', 'running', 'succeeded'])
    );
    for (const pair of observed) {
      if (temporalConsistent(pair.api, pair.temporal)) continue;
      const acceptable = await settlePair(request, state.tenant, run.ingestion_id, pair);
      expect(acceptable, `Temporal ${pair.temporal} while the API status is ${pair.api} never settled`).toBe(true);
    }

    const workflow = await describeSourceWorkflow(request, run.ingestion_id);
    expect(workflow?.workflowId, 'Temporal workflow ID equals the API workflow_id').toBe(final?.workflow_id);
    expect(final?.run_id, 'API run_id is the ingestion ID').toBe(run.ingestion_id);
    expect(workflow?.runId, 'Temporal reports an execution run ID').toBeTruthy();
  });

  test('Step 3 Run detail and documents: the .yml is skipped, every supported file succeeds', { tag: '@step-3' }, async ({ request }) => {
    test.skip(!state.ingestionId || state.finalStatus !== 'succeeded', 'step 2 must succeed first');

    const detail: IngestionDetail = await getIngestion(request, state.tenant, state.ingestionId!);
    await expectMatchesSchema(detail, 'IngestionOut');

    const { supported, unsupported } = attachmentsOfRun();
    expect.soft(supported.length, 'the run pages carry the 15 supported attachments').toBe(SUPPORTED_ATTACHMENT_COUNT);
    expect.soft(unsupported.map((a) => a.title), 'the unsupported file is the .yml').toEqual([UNSUPPORTED_FILE]);

    // Documents: one per run page plus one per supported attachment; none for the unsupported file.
    const documents = await listAllIngestionDocuments(request, state.tenant, state.ingestionId!);
    expect.soft(documents.length, 'documents = pages + supported attachments').toBe(expectedDocuments());
    for (const id of [...runPageIds(), ...supported.map(attachmentIdOf)]) {
      expect.soft(documents.some((doc) => doc.document_ref.includes(id)), `a document for ${id}`).toBe(true);
    }
    for (const attachment of unsupported) {
      expect.soft(documents.some((doc) => doc.document_ref.includes(attachmentIdOf(attachment))), `${attachment.title} must not be a document`).toBe(
        false
      );
    }
    for (const doc of documents) expect.soft(doc.status, `${doc.document_ref} status`).toBe('succeeded');

    // Counters: exactly the unsupported files are skipped; processed + skipped + failed = discovered.
    const { counters } = detail;
    expect.soft(counters.failed, 'no failed items').toBe(0);
    expect.soft(counters.skipped, 'the skipped count equals the unsupported files of the run').toBe(unsupported.length);
    expect.soft(counters.processed, 'processed = the pages and the supported attachments').toBe(expectedDocuments());
    expect
      .soft(counters.processed + counters.skipped + counters.failed, 'processed + skipped + failed = discovered')
      .toBe(counters.discovered);

    const events = await admin(request, state.tenant, 'GET', `/v1/admin/ingestions/${state.ingestionId}/events`);
    expect.soft(events.status()).toBe(200);
    const completed = parseSse(await events.text()).filter((event) => event.event === 'run.completed');
    expect.soft(completed.length, 'the stream must hold exactly one run.completed event').toBe(1);
    const finishReason = completed.length === 1 ? (JSON.parse(completed[0].data) as { finish_reason?: string }).finish_reason : undefined;
    expect.soft(finishReason, 'run.completed must carry finish_reason succeeded').toBe('succeeded');
  });

  test('Step 4 Qdrant chunks carry the Confluence metadata of the run snapshot, page by page and attachment by attachment', { tag: '@step-4' }, async () => {
    skipIfEnvMissing('QDRANT_URL');
    test.skip(state.finalStatus !== 'succeeded', 'step 2 must succeed first');

    const collection = `harborrag_${state.tenant}_evidence`;
    const points = await scrollAll(collection, { must: [{ key: 'connector_type', match: { value: 'confluence' } }] });
    expect.soft(points.length, 'Qdrant must hold Confluence chunks for this tenant').toBeGreaterThan(0);

    // Every chunk: identity, document and graph keys are filled, and the text is not empty. chunk_id is unique.
    const chunkIds = new Set<unknown>();
    for (const point of points) {
      const payload = point.payload ?? {};
      const label = `chunk ${String(payload.chunk_id)}`;
      for (const field of [
        'chunk_id',
        'logical_chunk_id',
        'document_id',
        'document_version_id',
        'source_scope_id',
        'graph_chunk_node_key',
        'graph_source_node_key',
        'content',
        'content_hash'
      ]) {
        expect.soft(isFilled(payload[field]), `${label} ${field} is filled`).toBe(true);
      }
      expect.soft(payload.connector_type, `${label} connector_type`).toBe('confluence');
      expect.soft(['confluence_page', 'attachment']).toContain(payload.document_kind);
      // chunk_kind: ChunkKind values the Confluence connector produces (harborrag_core chunking/schemas.py); a comment chunk is ["comment"] only.
      const kinds = Array.isArray(payload.chunk_kind) ? payload.chunk_kind : [];
      expect.soft(kinds.length, `${label} chunk_kind has one value`).toBe(1);
      for (const kind of kinds) {
        expect.soft(['text', 'table', 'code', 'comment'], `${label} chunk_kind ${String(kind)} is a Confluence kind`).toContain(String(kind));
      }
      chunkIds.add(payload.chunk_id);
    }
    expect.soft(chunkIds.size, 'chunk_id is unique per point').toBe(points.length);

    // Page chunks (document_kind confluence_page, payload keys written by the backend): page_id is one of the run pages,
    // and every page of the run has chunks whose metadata equals the snapshot: space_id, author, labels, last_modified.
    const pagePoints = points.filter((point) => String(point.payload?.document_kind) === 'confluence_page');
    const pageIds = new Set(pagePoints.map((point) => String(point.payload?.page_id)));
    expect.soft([...pageIds].sort(), 'page_id of the page chunks equals the content ID of each run page').toEqual([...runPageIds()].sort());

    for (const pageId of runPageIds()) {
      const page = snapshotOf(pageId);
      const chunks = pagePoints.filter((point) => String(point.payload?.page_id) === pageId);
      expect.soft(chunks.length, `${pageId} has chunks`).toBeGreaterThan(0);
      for (const chunk of chunks) {
        const payload = chunk.payload ?? {};
        const label = `${pageId} chunk ${String(payload.chunk_id)}`;
        expect.soft(String(payload.space_id), `${label} space_id`).toBe(page.spaceId);
        expect.soft(String(payload.page_id), `${label} page_id`).toBe(pageId);
        expect.soft(payload.document_kind, `${label} document_kind`).toBe('confluence_page');
        // author: a comment chunk carries its comment's author, a body chunk carries the page's author.
        // Attachment chunks are not checked for author.
        const isComment = Array.isArray(payload.chunk_kind) && payload.chunk_kind.includes('comment');
        // created_at: a body chunk carries the page's creation date; a comment chunk carries its comment's date.
        if (isComment) {
          expect.soft(Number.isNaN(Date.parse(String(payload.created_at))), `${label} comment created_at is a date`).toBe(false);
        } else {
          expect.soft(Date.parse(String(payload.created_at)), `${label} created_at`).toBe(Date.parse(page.createdAt));
        }
        if (isComment) {
          expect.soft(page.commentAuthors, `${label} comment author is one of the comment authors of the page`).toContain(payload.author);
        } else {
          expect.soft(payload.author, `${label} body chunk author equals the page author`).toBe(page.author);
        }
        expect.soft([...((payload.labels as string[]) ?? [])].sort(), `${label} labels`).toEqual(page.labels);
        expect.soft(Date.parse(String(payload.last_modified)), `${label} last_modified`).toBe(Date.parse(page.updatedAt));
        // status is set by the connector on comments only (document_transform.py); page body chunks carry none.
        if (isComment) {
          expect.soft(isFilled(payload.status), `${label} comment status is filled`).toBe(true);
        }
      }
    }

    // Attachment chunks (document_kind attachment): exactly the supported files of the run, each with its file name
    // in document_title and a parent page of the run in parent_source_item_id, and no other file.
    const { supported } = attachmentsOfRun();
    const attachmentPoints = points.filter((point) => String(point.payload?.document_kind) === 'attachment');
    const expectedTitles = supported.map((attachment) => attachment.title).sort();
    const storedTitles = [...new Set(attachmentPoints.map((point) => String(point.payload?.document_title)))].sort();
    expect.soft(storedTitles, 'attachment chunks hold exactly the supported files of the run').toEqual(expectedTitles);
    for (const point of attachmentPoints) {
      const payload = point.payload ?? {};
      const label = `${String(payload.document_title)} chunk ${String(payload.chunk_id)}`;
      // The parent page is named by parent_source_item_id. Attachments have no labels (empty list). Space, page and
      // dates are not checked on attachments yet (HARBORRAG-1608 narrowed; author is not checked either).
      expect.soft(String(payload.parent_source_item_id), `${label} parent page`).toMatch(new RegExp(runPageIds().join('|')));
      expect.soft(payload.labels ?? [], `${label} has no labels`).toEqual([]);
    }
  });

  // Known bug HARBORRAG-1608: attachment chunks have no created_at / last_modified. test.fail() marks the test as expected to
  // fail, so it stays green while the bug is open, and reports "unexpected pass" once the backend adds the fields.
  test('Step 4b known bug HARBORRAG-1608: attachment chunks carry created_at and last_modified', { tag: '@step-4' }, async () => {
    test.fail(true, 'HARBORRAG-1608: attachment chunks miss created_at and last_modified in the evidence payload');
    skipIfEnvMissing('QDRANT_URL');
    test.skip(state.finalStatus !== 'succeeded', 'step 2 must succeed first');

    const points = await scrollAll(`harborrag_${state.tenant}_evidence`, { must: [{ key: 'connector_type', match: { value: 'confluence' } }] });
    const attachmentPoints = points.filter((point) => String(point.payload?.document_kind) === 'attachment');
    expect(attachmentPoints.length, 'attachment chunks exist for this run').toBeGreaterThan(0);
    for (const point of attachmentPoints) {
      const payload = point.payload ?? {};
      const label = `${String(payload.document_title)} chunk ${String(payload.chunk_id)}`;
      expect(Number.isNaN(Date.parse(String(payload.created_at))), `${label} created_at is a date`).toBe(false);
      expect(Number.isNaN(Date.parse(String(payload.last_modified))), `${label} last_modified is a date`).toBe(false);
    }
  });

  test('Step 5 FalkorDB graph: pages, attachments, versions, comments and chunks match the run snapshot', { tag: '@step-5' }, async () => {
    skipIfEnvMissing('QDRANT_URL');
    test.skip(state.finalStatus !== 'succeeded', 'step 2 must succeed first');

    const graphName = await graphDataReader.resolveGraphNameForTenant(state.tenant);
    expect.soft(graphName, `graph of tenant ${state.tenant}`).toBeTruthy();
    const graph = new IngestionGraphReader(graphName!);
    const { supported } = attachmentsOfRun();

    // Nodes: the run pages and their ancestors (the backend adds a page node for each ancestor), the supported
    // attachments, one space and one chunk node per Qdrant point.
    const ancestorIds = [...new Set(requireSnapshot().flatMap((page) => page.ancestorIds))];
    const graphPages = await graph.logicalIds('confluence_page');
    const unexpectedPages = graphPages.filter((id) => !runPageIds().includes(id) && !ancestorIds.includes(id));
    expect.soft(unexpectedPages, 'every graph page is a run page or an ancestor of one').toEqual([]);
    expect.soft(
      graphPages.filter((id) => runPageIds().includes(id)).sort(),
      'every run page is a graph page'
    ).toEqual([...runPageIds()].sort());
    // Attachments: a graph attachment is a supported file of the run; the unsupported .yml has no node.
    const yml = attachmentsOfRun().unsupported.map(attachmentIdOf);
    const graphAttachments = await graph.logicalIds('confluence_attachment');
    expect.soft(graphAttachments.filter((id) => yml.includes(id)), 'the unsupported .yml has no graph node').toEqual([]);
    expect.soft(graphAttachments, 'graph attachments equal the supported attachments').toEqual(supported.map(attachmentIdOf).sort());
    expect.soft(await graph.countEntities('confluence_space'), 'one space node for the run').toBe(1);

    // Edges: every page has exactly one version; the rich page holds one HAS_ATTACHMENT edge per supported file.
    const versions = await graph.edgeCountLabels('confluence_page', 'HAS_VERSION');
    expect.soft(versions, 'each run page has exactly one HAS_VERSION edge').toEqual(expect.arrayContaining(runPageIds().map((id) => `${id}:1`)));
    const attachments = await graph.edgeCountLabels('confluence_page', 'HAS_ATTACHMENT');
    expect.soft(attachments, 'the rich page has one HAS_ATTACHMENT edge per supported file').toEqual(
      expect.arrayContaining([`${richPage()}:${SUPPORTED_ATTACHMENT_COUNT}`])
    );

    // Every attachment version has at least one chunk.
    const chunksPerAttachment = await graph.chunksPerDocument('confluence_page', 'HAS_ATTACHMENT');
    expect.soft(chunksPerAttachment.length, 'one graph attachment version per supported file').toBe(SUPPORTED_ATTACHMENT_COUNT);
    expect.soft(chunksPerAttachment.filter((chunks) => chunks === 0).length, 'every attachment version has at least one chunk').toBe(0);

    // Comment nodes: one per comment of the comments page.
    expect.soft(
      await graph.countVersionChildren('confluence_page', commentsPage(), 'comment'),
      `one comment node per comment on ${commentsPage()}`
    ).toBe(snapshotOf(commentsPage()).commentCount);

    // Chunk nodes equal the Qdrant points of the run, and each point's graph keys name its own node.
    const points = await scrollAll(`harborrag_${state.tenant}_evidence`, { must: [{ key: 'connector_type', match: { value: 'confluence' } }] });
    expect.soft(await graph.countChunks(), 'chunk nodes equal the Qdrant points of the run').toBe(points.length);

    const chunkNodes = await graph.chunkIdByNodeKey();
    const sourceNodes = await graph.sourceNodesByKey(['confluence_page', 'confluence_attachment']);
    for (const point of points) {
      const payload = point.payload ?? {};
      const chunkId = String(payload.chunk_id);
      expect.soft(chunkNodes.get(String(payload.graph_chunk_node_key)), `chunk ${chunkId} graph_chunk_node_key names its own chunk node`).toBe(chunkId);

      const isPage = String(payload.document_kind) === 'confluence_page';
      const source = sourceNodes.get(String(payload.graph_source_node_key));
      expect.soft(source?.entity, `chunk ${chunkId} graph_source_node_key names a ${isPage ? 'page' : 'attachment'} node`).toBe(
        isPage ? 'confluence_page' : 'confluence_attachment'
      );
      // Qdrant calls the attachment kind 'attachment'; the graph node type is confluence_attachment.
      if (isPage) expect.soft(source?.logical, `chunk ${chunkId} graph_source_node_key is its page`).toBe(String(payload.page_id));
    }
  });

  test.describe('MCP checks (steps 6-12)', { tag: '@mcp' }, () => {
    test.beforeEach(() => {
      skipIfEnvMissing(...MCP_ENV);
      test.skip(state.finalStatus !== 'succeeded', 'step 2 must succeed first');
    });

    test('Step 6 vector_search ranks the SSO page first for "Zephyr-Alpha-7731 SSO token"', async () => {
      const result = await vectorSearch(mcp!, state.tenant, ZEPHYR_QUERY);
      const top = hitsOf(result)[0];
      expect.soft(top, 'vector_search returns at least one hit').toBeDefined();
      expect.soft(JSON.stringify(top), `the top hit must be a chunk of ${ssoPage()}`).toContain(ssoPage());
      expect.soft(JSON.stringify(top), 'the top hit must carry the keyword').toContain(ZEPHYR_KEYWORD);
    });

    test('Step 7 both comment keywords are returned as comment chunks of the comments page, each once', async () => {
      // A comment chunk has chunk_kind ["comment"] and source_item_id = the page it belongs to (it has no parent filter key).
      for (const keyword of COMMENT_KEYWORDS) {
        const result = await vectorSearch(mcp!, state.tenant, keyword);
        const matches = hitsOf(result).filter(
          (hit) => JSON.stringify(hit).includes(keyword) && JSON.stringify(hit).includes(pageRef(commentsPage()))
        );
        expect.soft(matches.length, `${keyword} is returned once under ${commentsPage()}`).toBe(1);
      }
    });

    test('Step 8 each of the 30 attachment keywords is found in an attachment chunk of the rich page; the .yml keywords are not', async ({ request }) => {
      for (const attachment of SUPPORTED_ATTACHMENTS) {
        for (const keyword of attachment.keywords) {
          const result = await vectorSearch(mcp!, state.tenant, keyword, { parent_source_item_id: pageRef(richPage()) });
          const hits = confluenceAttachmentHits(result, keyword);
          expect.soft(hits, `${keyword} (${attachment.file}) is an attachment chunk of ${richPage()}`).not.toEqual([]);
        }
      }
      // The page text keyword is a page chunk, not an attachment chunk.
      // The page's own chunks have no parent key; they name the page in source_item_id.
      const text = hitsOf(await vectorSearch(mcp!, state.tenant, PAGE_KEYWORD)).filter(
        (hit) => JSON.stringify(hit).includes(PAGE_KEYWORD) && JSON.stringify(hit).includes(`"source_item_id":"${pageRef(richPage())}"`)
      );
      expect.soft(text.length, 'page text keyword is a chunk of the rich page').toBeGreaterThan(0);

      for (const keyword of UNSUPPORTED_KEYWORDS) {
        await expectNoAttachmentChunkWith(mcp!, state.tenant, keyword);
      }
      const { documents } = await listDocuments(mcp!, state.tenant);
      expect.soft(documents.some((doc) => doc.title === UNSUPPORTED_FILE), 'the .yml is not listed').toBe(false);
      const ingested = await listAllIngestionDocuments(request, state.tenant, state.ingestionId!);
      const yml = attachmentsOfRun().unsupported[0];
      expect.soft(ingested.some((doc) => doc.document_ref.includes(attachmentIdOf(yml))), 'no .yml document row').toBe(false);
    });

    test('Step 9 list_sources shows a Confluence source with freshness; list_documents equals the ingestion documents', async ({ request }) => {
      const { sources, complete: sourcesComplete } = await listSources(mcp!, state.tenant);
      expect.soft(sourcesComplete, 'list_sources must be complete').toBe(true);
      const confluenceSources = sources.filter((source) => source.connector_type === 'confluence');
      expect.soft(confluenceSources.length, 'one Confluence source for the run').toBe(1);
      expect.soft(confluenceSources[0].ingestion_state).toBe('COMPLETED');
      expect.soft(confluenceSources[0].last_successful_ingestion_at, 'freshness: last successful ingestion').toBeTruthy();
      expect.soft(confluenceSources[0].active_document_count, 'source document count = pages + supported attachments').toBe(expectedDocuments());

      const { documents, complete: documentsComplete } = await listDocuments(mcp!, state.tenant);
      expect.soft(documentsComplete, 'list_documents must be complete').toBe(true);
      expect.soft(documents.length).toBe(expectedDocuments());
      expect.soft(documents.every((doc) => doc.connector_type === 'confluence')).toBe(true);

      const ingestionDocs = await listAllIngestionDocuments(request, state.tenant, state.ingestionId!);
      expect.soft(documents.map((doc) => doc.document_id).sort(), 'list_documents ids equal the ingestion documents').toEqual(
        ingestionDocs.map((doc) => doc.document_id).sort()
      );
    });

    test('Step 10 attachments: every supported file has a success document, id, title, media type and size, and its chunks name the file', async ({
      request
    }) => {
      const { supported } = attachmentsOfRun();
      const statusByRef = new Map(
        (await listAllIngestionDocuments(request, state.tenant, state.ingestionId!)).map((doc) => [doc.document_ref, doc.status])
      );
      const entries = supported.map((attachment) => ({
        id: attachmentIdOf(attachment),
        title: attachment.title,
        mediaType: attachment.mediaType,
        sizeBytes: attachment.fileSize,
        success: [...statusByRef.entries()].some(([ref, status]) => ref.includes(attachmentIdOf(attachment)) && status === 'succeeded')
      }));
      expect.soft(entries.map((entry) => entry.title).sort(), 'the attachments entry lists the 15 supported files').toEqual(
        SUPPORTED_ATTACHMENTS.map((attachment) => attachment.file).sort()
      );
      for (const entry of entries) {
        expect.soft(entry.id, `${entry.title} id`).toBeTruthy();
        expect.soft(entry.mediaType, `${entry.title} media_type`).toBeTruthy();
        expect.soft(entry.sizeBytes, `${entry.title} size_bytes`).toBeGreaterThan(0);
        expect.soft(entry.success, `${entry.title} success`).toBe(true);
      }

      // Each supported file: its keywords are in chunks whose file name is that file, under the rich page.
      for (const attachment of SUPPORTED_ATTACHMENTS) {
        for (const keyword of attachment.keywords) {
          const hits = confluenceAttachmentHits(await vectorSearch(mcp!, state.tenant, keyword, { parent_source_item_id: pageRef(richPage()) }), keyword);
          expect.soft(JSON.stringify(hits), `${keyword} chunk names ${attachment.file}`).toContain(attachment.file);
        }
      }
    });

    test('Step 11 graph run: the content and graph ingestion of the rich page and child page succeed in the graph tenant', async ({ request }) => {
      skipIfEnvMissing(...TEMPORAL_ENV);
      await ensureProject(request, state.graphTenant, state.graphProject, `E2E Confluence 1364 graph ${runId}`);
      await ensureConnection(
        request,
        state.graphTenant,
        state.graphProject,
        CONNECTION_ID,
        confluenceConnectionBody({
          name: CONNECTION_ID,
          baseUrl: confluenceUrl!,
          email: config.atlassian.email!,
          apiToken: config.atlassian.apiToken!,
          spaceKey: CONFLUENCE_SPACE,
          includeLabels: [E2E_LABEL]
        })
      );
      const run = await startIngestion(request, state.graphTenant, state.graphProject, CONNECTION_ID);
      state.graphIngestionId = run.ingestion_id;
      saveState();
      const { current } = await pollUntilTerminal(request, state.graphTenant, run.ingestion_id, run.status, { limitMs: 15 * 60_000 });
      expect.soft(current).toBe('succeeded');
    });

    test('Step 12 describe_graph lists the relations; the row keyword returns the rich page; parent_of links the child page to the rich page', async () => {
      const relations = await graphRelationTypes(mcp!);
      expect.soft(relations, 'relation types').toEqual(expect.arrayContaining(['parent_of', 'has_attachment', 'has_version', 'has_chunk']));

      const row = await vectorSearch(mcp!, state.graphTenant, ROW_KEYWORD);
      expect.soft(JSON.stringify(hitsOf(row)[0]), 'the top hit for the row keyword is a chunk of the rich page').toContain(richPage());

      // parent_of runs from the parent (subject) to the child (object): the rich page parent_of the child page.
      const richTitle = snapshotOf(richPage()).title;
      const children = await graphTriplets(mcp!, state.graphTenant, richPage(), "parent_of");
      expect.soft(children.outcome, `parent_of triplets with subject "${richTitle}"`).toBe('matched');
      expect.soft(
        children.triplets.some((triplet) => triplet.object.title === CHILD_TITLE && triplet.object.entity_type === 'confluence_page'),
        `"${richTitle}" is the parent of "${CHILD_TITLE}"`
      ).toBe(true);
    });
  });
});
