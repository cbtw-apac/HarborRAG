// HARBORRAG-1365 (E2E-FLOW-CONF-02): Confluence -> full ingestion, then incremental runs after an edit, a comment and a new
// page, then a force run. After each run only the changed page is processed, and retrieval stays correct: no chunk is
// returned twice and the content does not change after the force run.
//
// Step numbers match the steps of ticket HARBORRAG-1365. The setup check before them is not a ticket step.
//
// Steps run in order and share one run state (one tenant per run). Step 1 finds the 7 pages of the run by label and
// stores their IDs, so the later steps act on those pages only. It searches Confluence through the v2 API
// the pages with label auto-e2e-confluence-harborrag-1365 in the test space, and fails unless exactly 7 pages
// come back. Then it finds the pages the spec edits or comments on by their exact titles (each title must match one
// page). A page left with the label by an earlier run makes step 1 fail, so the label must be removed or the page deleted.
//
// Run with one worker: the steps share one run state file. A step that does not run in order is skipped.
//
// Checks follow the ticket: the ingestion API (runs, documents, counters), list_documents and vector_search through MCP.
// Qdrant and the graph are not checked here.
//
// Environment (names only; values stay in .env):
//   HARBORRAG_V2_CONFLUENCE_URL             site with the /wiki context, must be https://<site>.atlassian.net/wiki
//   HARBORRAG_V2_ATLASSIAN_EMAIL, HARBORRAG_V2_ATLASSIAN_API_TOKEN   Confluence read and write access
//   HARBORRAG_V2_CONFLUENCE_SPACE_KEY       must be the test space for this run (the ticket says AHI; see docs/confluence-labels.md)
//   HARBORRAG_MCP_URL, HARBORRAG_MCP_READER_KEY     the retrieval checks skip without them
//   CI                                      when set, a missing setting fails the run instead of skipping
//
// The spec writes to Confluence: it edits the body of "SSO login timeout (CONF-1365)", adds a comment to
// "Report export failure (CONF-1365)" and creates "Marlin page (CONF-1365) <run id>" under "QA Knowledge - Harborrag
// data test" (the run id is added because Confluence titles are unique per space). At the end it restores the body,
// deletes the comment and deletes the new page. If the account may not delete the page, it removes the page's label
// instead, so the next run still finds only its 7 pages. The PDF attachment on "CONF-1365 scope page 3" is added by
// hand and is not changed by the spec.
//
// Fixture data (keywords, texts, titles) is fixed by ticket HARBORRAG-1365. The keywords carry the suffix -CONF-1365
// so they do not collide with the HARBORRAG-1364 keywords. Change them only together with the ticket.

import { test, expect, newEvidenceContext, type APIRequestContext } from '../../../../../src/fixtures/ApiEvidence';
import { call } from '../../../../../src/api/clients/V2ApiClient';
import { expectMatchesSchema } from '../../../../../src/api/contract/OpenApiContract';
import { processedRefs } from '../../../../../src/api/services/IngestionDocuments';
import { runIngestionOnce, type IngestionCounters } from '../../../../../src/api/services/IngestionRunner';
import { config, missingEnv } from '../../../../../src/config/env';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { labelledConfluenceConnectionBody } from '../../../../../src/services/atlassian/ConfluenceConnection';
import { ConfluenceService } from '../../../../../src/services/atlassian/ConfluenceService';
import { ConfluenceWriter } from '../../../../../src/services/atlassian/ConfluenceWriter';
import { readConfluencePage } from '../../../../../src/services/atlassian/ConfluencePageSnapshot';
import { splitConfluenceAttachments } from '../../../../../src/services/atlassian/ConfluenceAttachments';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { sleep } from '../../../../../src/utils/sleep';
import { waitUntil } from '../../../../../src/utils/waitUntil';
import {
  confluenceAttachmentRef,
  confluencePageRef,
  findPagesByLabel,
  pageDocRefs,
  pageIdByTitle
} from '../../../../../src/services/atlassian/ConfluenceRefs';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { listDocuments } from '../../../../../src/services/mcp/McpReaders';
import { chunkIds, chunkSnapshot, hitsFromSource, mentioning, searchHits, type ChunkSnapshot } from '../../../../../src/services/mcp/McpVectorSearch';

// ---- Fixture data (ticket HARBORRAG-1365) ----

const CONNECTION_ID = 'confluence-main';
const CONFLUENCE_SPACE = config.atlassian.confluenceSpaceKey ?? '';
/** Label on every page of the run; the connection ingests only pages that carry it. Not shared with HARBORRAG-1364. */
const E2E_LABEL = 'auto-e2e-confluence-harborrag-1365';
const PAGE_COUNT = 7;

// Confluence titles are unique in a space, so the HARBORRAG-1365 pages carry the suffix (the 1364 pages keep the plain titles).
const SSO_TITLE = 'SSO login timeout (CONF-1365)';
const COMMENTS_TITLE = 'Report export failure (CONF-1365)';
/** The page that carries the PDF attachment (added by hand before the run). */
const PDF_PAGE_TITLE = 'CONF-1365 scope page 3';
// Parent of the page created in step 5: the QA Knowledge page the run pages sit under (page 288555019 in the test space).
const PARENT_TITLE = 'QA Knowledge - Harborrag data test';
const NEW_PAGE_TITLE = 'Marlin page (CONF-1365)';
const OLD_SENTENCE = 'login timeout when SSO token expires';

const SUFFIX = '-CONF-1365';
const ZEPHYR_OLD = `Zephyr-Alpha-7731${SUFFIX}`;
const ZEPHYR_NEW = `Zephyr-Gamma-9902${SUFFIX}`;
const BOREALIS = `Borealis-Beta-4420${SUFFIX}`;
const COMMENT_EXISTING = [`Comment-Kestrel-1001${SUFFIX}`, `Comment-Kestrel-1002${SUFFIX}`];
const COMMENT_NEW = `Comment-Kestrel-1003${SUFFIX}`;
const MARLIN = `Marlin-Delta-3305${SUFFIX}`;
/** Keyword of the PDF attachment (the file name of the attachment; the tenant keeps its hits apart). */
const PDF_KEYWORD = 'AUTO-PDF-KEY-4B7E2D';

const TOP_K = 20;
const RUN_LIMIT_MS = 15 * 60_000;
/** How long to wait for the Confluence search index to list a page the spec has just written. */
const INDEX_WAIT_MS = 10 * 60_000;
/** Wait after adding a comment, before the next run (comments are not in the search fields that can be polled). */
const COMMENT_SETTLE_MS = 60_000;

// ---- Environment and run state ----

const confluenceUrl = config.atlassian.confluenceUrl;
const hasConfluence = Boolean(confluenceUrl && config.atlassian.email && config.atlassian.apiToken);
// The reader key is read from HARBORRAG_MCP_READER_KEY; the key must be able to read the run tenant.
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_MCP_READER_KEY'];

type RunRecord = {
  ingestionId: string;
  /** Refs of the documents the run processed (status succeeded). */
  processed: string[];
  /** Refs of every document of the run. */
  refs: string[];
  /** Document IDs of every document of the run (compared with list_documents). */
  documentIds: string[];
  counters: IngestionCounters;
};

type ConfState = {
  tenant: string;
  project: string;
  /** IDs of the 7 pages of the run, and the pages the spec uses, found by title in step 1. */
  pageIds?: string[];
  sso?: string;
  comments?: string;
  pdfPage?: string;
  /** Refs of the supported attachments of the run pages, as Confluence lists them (v2) in step 1. */
  expectedAttachmentRefs?: string[];
  /** SSO page before the spec changed it. Restored at the end. */
  originalSso?: { title: string; storage: string };
  ssoEdited?: boolean;
  commentId?: string;
  newPageId?: string;
  runs: Record<string, RunRecord>;
  /** Chunks each keyword returned just before the force run (step 5), compared after it (step 6). */
  beforeForce?: Record<string, ChunkSnapshot[]>;
};

const { runId, state, save: saveState } = createRunContext<ConfState>('e2e-confluence-1365', (id) => ({
  tenant: `e2e_conf_f02_${id}`,
  project: `e2e-conf-f02-${id}`,
  runs: {}
}));

const requireSso = (): string => requireStored(state.sso, 'No run pages: step 1 must find them first');
const requireComments = (): string => requireStored(state.comments, 'No run pages: step 1 must find them first');
const requirePdfPage = (): string => requireStored(state.pdfPage, 'No run pages: step 1 must find them first');

// ---- Helpers local to this spec ----

/** Finds the 7 pages of the run by label and the pages the spec uses by title. */
async function discoverRunPages(request: APIRequestContext): Promise<{ pageIds: string[]; sso: string; comments: string; pdfPage: string }> {
  const found = await findPagesByLabel(request, { label: E2E_LABEL, space: CONFLUENCE_SPACE, expectedCount: PAGE_COUNT });
  return {
    pageIds: found.map((page) => page.id),
    sso: pageIdByTitle(found, SSO_TITLE),
    comments: pageIdByTitle(found, COMMENTS_TITLE),
    pdfPage: pageIdByTitle(found, PDF_PAGE_TITLE)
  };
}

/** Connection body of the run: the connection ingests only pages with the run label. */
const connectionBody = () => labelledConfluenceConnectionBody({ name: CONNECTION_ID, spaceKey: CONFLUENCE_SPACE, label: E2E_LABEL });

/** Runs one ingestion and stores what it processed. The step must succeed, or the test fails here. */
async function runStep(request: APIRequestContext, step: string, mode: 'incremental' | 'force') {
  const result = await runIngestionOnce(request, state.tenant, {
    projectId: state.project,
    projectName: `E2E Confluence 1365 ${runId}`,
    connectionId: CONNECTION_ID,
    connectionBody: connectionBody(),
    mode,
    limitMs: RUN_LIMIT_MS
  });
  const record: RunRecord = {
    ingestionId: result.ingestionId,
    processed: processedRefs(result.documents),
    refs: result.documents.map((doc) => doc.document_ref).sort(),
    documentIds: result.documents.map((doc) => doc.document_id).sort(),
    counters: result.detail.counters
  };
  state.runs[step] = record;
  saveState();
  expect(result.current, `step ${step} run status`).toBe('succeeded');
  return { ...result, ...record };
}

/** Skips the test unless the run of an earlier step exists (the steps are in order). */
const requireRun = (step: string): void => test.skip(!state.runs[step], `step ${step} must succeed first`);

/** Ref of one page of this run (confluence://<space>/<page id>). */
const pageRef = (pageId: string): string => confluencePageRef(CONFLUENCE_SPACE, pageId);

/** Hits of one page of this run (not of its attachments). */
const onPage = (hits: Array<Record<string, unknown>>, pageId: string): Array<Record<string, unknown>> =>
  hitsFromSource(hits, pageRef(pageId));

/** Hits whose text contains the given text. */
const withText = (hits: Array<Record<string, unknown>>, text: string): Array<Record<string, unknown>> => mentioning(hits, text);

/** Attachment chunks of the PDF page that carry the keyword. */
const pdfAttachmentHits = (hits: Array<Record<string, unknown>>, pdfPage: string): Array<Record<string, unknown>> =>
  hits.filter((hit) => {
    const text = JSON.stringify(hit);
    return text.includes(`${pageRef(pdfPage)}/attachments/`) && text.includes(PDF_KEYWORD);
  });

// ---- Tests ----

test.describe(
  'HARBORRAG-1365 Confluence -> ingestion incremental E2E',
  { tag: ['@HARBORRAG-1365', '@e2e', '@confluence'] },
  () => {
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
        mcpContext = await newEvidenceContext();
        mcp = new McpClient(mcpContext, config.mcp.url, config.mcp.readerKey ?? '');
        await mcp.initialize();
      }
    });

    test.afterAll(async () => {
      // Undo what the run changed, one part at a time, so one failure does not stop the others.
      const cleanupContext = await newEvidenceContext();
      const writer = new ConfluenceWriter(cleanupContext);
      if (state.commentId) {
        await writer.deleteFooterComment(state.commentId).catch((error) => console.warn(`cleanup comment: ${error}`));
      }
      if (state.ssoEdited && state.sso && state.originalSso) {
        await writer.updatePageBody(state.sso, state.originalSso.storage).catch((error) => console.warn(`cleanup SSO page: ${error}`));
      }
      if (state.newPageId) {
        // Delete the page when the account may; otherwise remove its label, so the next run does not count it as one of its 7 pages.
        const deleted = await writer.deletePage(state.newPageId).then(() => true, () => false);
        if (!deleted) {
          await writer
            .removeLabel(state.newPageId, E2E_LABEL)
            .catch((error) => console.warn(`cleanup new page label: ${error}`));
        }
      }
      await cleanupContext.dispose();
      await mcpContext?.dispose();
    });

    test.beforeEach(() => {
      test.skip(!hasConfluence, 'HARBORRAG_V2_CONFLUENCE_URL, HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN must be set in .env');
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

    test('Step 1 Full run: the run pages and their supported attachments are ingested and succeed; list_documents lists them', { tag: '@step-1' }, async ({
      request
    }) => {
      test.setTimeout(RUN_LIMIT_MS + 60_000);
      skipIfEnvMissing(...MCP_ENV);

      const found = await discoverRunPages(request);
      state.pageIds = found.pageIds;
      state.sso = found.sso;
      state.comments = found.comments;
      state.pdfPage = found.pdfPage;
      saveState();

      // Keep the SSO page as it is before any change: the spec checks the fixture, and restores it at the end.
      const sso = await new ConfluenceWriter(request).getPage(found.sso);
      expect(sso.storage, `${SSO_TITLE} has the sentence the edit replaces`).toContain(OLD_SENTENCE);
      state.originalSso = { title: sso.title, storage: sso.storage };
      saveState();

      // The first run of a tenant processes everything (the mode is incremental: there is nothing to skip yet).
      const run = await runStep(request, '1', 'incremental');

      // Documents: one per run page plus one per supported attachment, as Confluence lists them (v2), and nothing else.
      const pages = await Promise.all(found.pageIds.map((id) => readConfluencePage(request, confluenceUrl!, id)));
      const expectedAttachments = pages
        .flatMap((page) =>
          splitConfluenceAttachments(page.attachments).supported.map((attachment) => confluenceAttachmentRef(CONFLUENCE_SPACE, page.id, attachment.id))
        )
        .sort();
      state.expectedAttachmentRefs = expectedAttachments;
      saveState();
      expect(run.documents, `${found.pageIds.length} page documents and ${expectedAttachments.length} attachment documents`).toHaveLength(
        found.pageIds.length + expectedAttachments.length
      );
      for (const id of found.pageIds) {
        expect(run.refs.some((ref) => ref.split('/').pop() === id), `page ${id} has a document`).toBe(true);
      }
      const attachmentRefs = run.refs.filter((ref) => ref.includes('/attachments/'));
      expect(attachmentRefs, 'attachment documents are the supported attachments of the run pages in Confluence').toEqual(expectedAttachments);
      for (const doc of run.documents) expect(doc.status, `${doc.document_ref} status`).toBe('succeeded');

      const { counters } = run.detail;
      expect(counters.failed, 'no failed items').toBe(0);
      expect(counters.processed + counters.skipped + counters.failed, 'processed + skipped + failed = discovered').toBe(counters.discovered);

      // list_documents holds the same documents as the ingestion.
      skipIfEnvMissing(...MCP_ENV);
      const listed = await listDocuments(mcp!, state.tenant);
      expect(listed.complete, 'list_documents is complete').toBe(true);
      expect(listed.documents.map((doc) => doc.document_id).sort(), 'list_documents equals the ingestion documents').toEqual(run.documentIds);

      // Retrieval: the old SSO keyword is found on the SSO page, and the PDF keyword on its attachment.
      const hits = await searchHits(mcp!, state.tenant, ZEPHYR_OLD, TOP_K);
      expect(onPage(hits, found.sso), 'the SSO page is searchable with its old keyword').not.toEqual([]);
      const pdfHits = await searchHits(mcp!, state.tenant, PDF_KEYWORD, TOP_K);
      expect(pdfAttachmentHits(pdfHits, found.pdfPage), 'the PDF keyword is an attachment chunk of the PDF page').not.toEqual([]);
    });

    test('Step 2 Incremental run with no change: every document is skipped, retrieval returns each chunk once', { tag: '@step-2' }, async ({
      request
    }) => {
      test.setTimeout(RUN_LIMIT_MS + 60_000);
      requireRun('1');
      skipIfEnvMissing(...MCP_ENV);
      const before = state.runs['1'];

      const run = await runStep(request, '2', 'incremental');
      expect(processedRefs(run.documents), 'no document is processed').toEqual([]);
      for (const doc of run.documents) expect(doc.status.toLowerCase(), `${doc.document_ref} status`).toBe('skipped');
      expect(run.documents.map((doc) => doc.document_ref).sort(), 'the same documents are listed').toEqual(before.refs);

      const hits = await searchHits(mcp!, state.tenant, ZEPHYR_OLD, TOP_K);
      expect(new Set(chunkIds(hits)).size, 'each chunk is returned once').toBe(hits.length);
    });

    test('Step 3 Edit the SSO page: only that page is processed, the new keyword finds it, the old sentence is gone', { tag: '@step-3' }, async ({
      request
    }) => {
      test.setTimeout(RUN_LIMIT_MS + 60_000);
      requireRun('2');
      skipIfEnvMissing(...MCP_ENV);
      const sso = requireSso();
      const comments = requireComments();

      state.ssoEdited = true;
      saveState();
      const writer = new ConfluenceWriter(request);
      await writer.updatePageBody(sso, `<p>${ZEPHYR_NEW} replaces ${ZEPHYR_OLD}</p><p>${BOREALIS}</p>`);
      const edited = await writer.getPage(sso);
      await waitUntil(`the SSO page version ${edited.version}`, async () => {
        const results = await new ConfluenceService(request).findPagesByTitle(CONFLUENCE_SPACE, SSO_TITLE);
        return results[0]?.version?.number === edited.version;
      });

      const run = await runStep(request, '3', 'incremental');
      expect(pageDocRefs(run.processed), 'the SSO page is processed').toEqual([pageRef(sso)]);
      expect(run.processed.every((ref) => ref.includes(sso)), 'nothing else is processed').toBe(true);

      const newHits = await searchHits(mcp!, state.tenant, ZEPHYR_NEW, TOP_K);
      expect(onPage(newHits, sso), 'the new keyword returns the SSO page').not.toEqual([]);

      const sentenceHits = await searchHits(mcp!, state.tenant, OLD_SENTENCE, TOP_K);
      expect(withText(onPage(sentenceHits, sso), OLD_SENTENCE), 'the old sentence is gone from the SSO page').toEqual([]);

      const borealisHits = await searchHits(mcp!, state.tenant, BOREALIS, TOP_K);
      expect(onPage(borealisHits, sso), 'the unchanged keyword still returns the SSO page').not.toEqual([]);

      const commentHits = await searchHits(mcp!, state.tenant, COMMENT_EXISTING[0], TOP_K);
      expect(onPage(commentHits, comments), `${COMMENTS_TITLE} is still found`).not.toEqual([]);
    });

    test('Step 4 Add a comment: only the commented page is processed, the new comment is found, each old comment once', { tag: '@step-4' }, async ({
      request
    }) => {
      test.setTimeout(RUN_LIMIT_MS + 60_000);
      requireRun('3');
      skipIfEnvMissing(...MCP_ENV);
      const comments = requireComments();

      state.commentId = await new ConfluenceWriter(request).addComment(comments, `<p>${COMMENT_NEW}</p>`);
      saveState();
      // A comment is not in the page search fields, so there is nothing to poll: wait for the comment to be indexed.
      await sleep(COMMENT_SETTLE_MS);

      const run = await runStep(request, '4', 'incremental');
      expect(pageDocRefs(run.processed), 'only the commented page is processed').toEqual([pageRef(comments)]);
      expect(run.processed.every((ref) => ref.includes(comments)), 'nothing else is processed').toBe(true);

      const newHits = await searchHits(mcp!, state.tenant, COMMENT_NEW, TOP_K);
      expect(onPage(newHits, comments), 'the new comment is found under the page').not.toEqual([]);

      // Each old comment is found on the page, and no chunk is returned twice.
      for (const keyword of COMMENT_EXISTING) {
        const hits = withText(onPage(await searchHits(mcp!, state.tenant, keyword, TOP_K), comments), keyword);
        expect(hits.length, `${keyword} is found on the page`).toBeGreaterThan(0);
        expect(new Set(chunkIds(hits)).size, `${keyword}: each chunk is returned once`).toBe(hits.length);
      }
    });

    test('Step 5 Create a page under the parent: only the new page is processed, it is searchable, nothing is duplicated', { tag: '@step-5' }, async ({
      request
    }) => {
      test.setTimeout(INDEX_WAIT_MS + RUN_LIMIT_MS + 60_000);
      requireRun('4');
      skipIfEnvMissing(...MCP_ENV);

      const parents = await new ConfluenceService(request).findPagesByTitle(CONFLUENCE_SPACE, PARENT_TITLE);
      expect(parents, `one page titled "${PARENT_TITLE}"`).toHaveLength(1);

      const writer = new ConfluenceWriter(request);
      state.newPageId = await writer.createPage({
        spaceKey: CONFLUENCE_SPACE,
        // Confluence titles are unique per space. A page left by an earlier run keeps its title, so this run adds its run ID.
        title: `${NEW_PAGE_TITLE} ${runId}`,
        parentId: String(parents[0].id),
        storage: `<p>${MARLIN}</p>`
      });
      saveState();
      await writer.addLabel(state.newPageId, E2E_LABEL);
      const newPageId = state.newPageId;
      // The connector finds pages through the Confluence search index, which lags behind a write. Wait until the index
      // lists the new page with its label; the run starts only after that, so it can discover the page.
      await waitUntil(
        `the search index lists the new page ${newPageId} with its label`,
        async () =>
          (await new ConfluenceService(request).searchIndexedPageIds(`label = "${E2E_LABEL}" and space = "${CONFLUENCE_SPACE}" and type = page`)).includes(
            newPageId
          ),
        INDEX_WAIT_MS
      );

      const run = await runStep(request, '5', 'incremental');
      // Snapshot the chunks of three keywords before the force run; step 6 compares against them. Taken right after the run,
      // so a failed assertion below does not leave step 6 without a snapshot.
      state.beforeForce = {};
      for (const keyword of [ZEPHYR_NEW, COMMENT_EXISTING[0], PDF_KEYWORD]) {
        state.beforeForce[keyword] = chunkSnapshot(await searchHits(mcp!, state.tenant, keyword, TOP_K));
      }
      saveState();

      expect(pageDocRefs(run.processed), 'only the new page is processed').toEqual([pageRef(newPageId)]);
      expect(pageDocRefs(run.refs), `${PAGE_COUNT + 1} page documents`).toHaveLength(PAGE_COUNT + 1);

      const listed = await listDocuments(mcp!, state.tenant);
      expect(listed.documents.map((doc) => doc.document_id).sort(), 'list_documents equals the ingestion documents').toEqual(run.documentIds);

      const hits = await searchHits(mcp!, state.tenant, MARLIN, TOP_K);
      expect(onPage(hits, newPageId), 'the new keyword returns the new page').not.toEqual([]);
      expect(new Set(chunkIds(hits)).size, 'no chunk is returned twice').toBe(hits.length);

      expect(
        pdfAttachmentHits(await searchHits(mcp!, state.tenant, PDF_KEYWORD, TOP_K), requirePdfPage()),
        'the PDF keyword returns the attachment chunk'
      ).not.toEqual([]);
    });

    test('Step 6 Force run: every document is processed again, no chunk is repeated, the content equals the content before', { tag: '@step-6' }, async ({
      request
    }) => {
      test.setTimeout(RUN_LIMIT_MS + 60_000);
      requireRun('5');
      skipIfEnvMissing(...MCP_ENV);
      const before = state.runs['5'];

      const run = await runStep(request, '6', 'force');
      expect(run.documents.map((doc) => doc.document_ref).sort(), 'the same documents are listed').toEqual(before.refs);

      const listed = await listDocuments(mcp!, state.tenant);
      expect(listed.documents.map((doc) => doc.document_id).sort(), 'list_documents equals the ingestion documents').toEqual(run.documentIds);

      const snapshots = requireStored(state.beforeForce, 'No snapshots: step 5 must take them first');
      for (const keyword of Object.keys(snapshots)) {
        const hits = await searchHits(mcp!, state.tenant, keyword, TOP_K);
        expect(new Set(chunkIds(hits)).size, `${keyword}: no chunk_id appears twice`).toBe(hits.length);
        expect(chunkSnapshot(hits), `${keyword}: content is identical to before the force run`).toEqual(snapshots[keyword]);
      }
      const pdf = pdfAttachmentHits(await searchHits(mcp!, state.tenant, PDF_KEYWORD, TOP_K), requirePdfPage());
      expect(pdf, 'the PDF keyword still returns the attachment chunk after the force run').not.toEqual([]);
    });
  }
);
