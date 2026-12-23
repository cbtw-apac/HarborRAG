import { test, expect, type APIRequestContext, type APIResponse } from '@playwright/test';
import { config } from '../../../../../src/config/env';
import {
  createChatProject,
  createForeignProject,
  deleteChatProject,
  deleteForeignProject,
  type ChatProject
} from '../../../../../src/api/services/ChatProject';
import {
  answered,
  COMPLETIONS,
  complete,
  createSession,
  eventSequence,
  getHistory,
  listScope,
  listSessions,
  makeSession,
  newSession,
  projectDocumentIds,
  SESSIONS,
  skipNoIndexedContent,
  startStreamingCompletion,
  streamFrames
} from '../../../../../src/api/services/ChatService';
import { applyAuth } from '../../../../../src/api/clients/BaseApiClient';
import { call, hasToken, uniqueId } from '../../../../../src/api/clients/V2ApiClient';
import { isRbacEnforced } from '../../../../../src/api/services/ConnectionsService';
import { expectApiError, expectMatchesSchema } from '../../../../../src/api/contract/OpenApiContract';
import { PostgresService } from '../../../../../src/services/postgres/PostgresService';
import { storedMessages, storedSessionProject } from '../../../../../src/services/postgres/ChatStore';
import { MAX_MESSAGE_LENGTH, QUESTION } from '../../../../../src/data/factories/chat/ChatPayloads';
import type { Completion, SessionPage } from '../../../../../src/api/models/ChatModels';

/**
 * HARBORRAG-1435 — Minimal chat: sessions, classic/instant completions with
 * citations, history, validation, streaming SSE, idempotent retry, stream limit, list my sessions (AC10).
 *
 * Out of scope: checking that `trace_id` resolves to a Langfuse trace (AC2).
 * Only the value stored with the message is checked.
 *
 * Completions need indexed content in the project the suite creates. When it has none
 * (409 no_indexed_content, e.g. the Jira settings are missing) those tests skip with that reason. Set
 * REQUIRE_INDEXED=1 to make that a failure instead (use it on CI so a skip
 * cannot hide missing coverage).
 *
 * Shared API calls and helpers live in src/api/services/ChatService.ts; the question and length limit in
 * src/data/factories/chat/ChatPayloads.ts.
 *
 * Open questions referenced below: OQ-1435-02, OQ-1435-03, OQ-1435-04.
 */

// The suite creates its own project and indexes it once per worker (see createChatProject); it does not read
// HARBORRAG_V2_PROJECT_ID. Tests of one file run in order in one worker, so there is one project per run.
test.describe.configure({ mode: 'default' });

let project: ChatProject;

// Read-only connection to the control database (POSTGRES_* in the environment). Used only to check what was stored.
const pg = new PostgresService();

test.beforeAll(async ({ playwright }) => {
  test.setTimeout(12 * 60_000);
  const api = await playwright.request.newContext({ baseURL: config.apiBaseUrl });
  try {
    project = await createChatProject(api, { prefix: 'chat-1435' });
  } finally {
    await api.dispose();
  }
  if (!project.indexed) {
    test.info().annotations.push({ type: 'chat-project', description: `${project.projectId}: ${project.note}` });
  }
});

test.afterAll(async ({ playwright }) => {
  await pg.close();
  if (!project) return;
  const api = await playwright.request.newContext({ baseURL: config.apiBaseUrl });
  try {
    await deleteChatProject(api, project.projectId);
  } finally {
    await api.dispose();
  }
});

// Bound to the fixture project of this run, so the tests read the same as before the helpers moved.
const newChatSession = (request: APIRequestContext, title?: string) => newSession(request, project.projectId, title);
const answerOf = (response: APIResponse) => answered(response, project);

// ------------------------------------------------------------------ tests

test.describe('HARBORRAG-1435 Minimal chat', () => {
  // ---- AC1
  test('CHAT_TC_001 AC1 reader creates a session; unknown project is 422 reference_not_found; profile_id is 422', async ({
    request
  }) => {
    const created = await createSession(request, { title: 'Go candidates in Hanoi', project_id: project.projectId });
    expect(created.status()).toBe(201);
    const session = await created.json();
    expect(session.session_id).toMatch(/^ses_/);
    expect(session.title).toBe('Go candidates in Hanoi');
    expect(session.project_id).toBe(project.projectId);
    expect(session.profile_id).toBeNull();
    expect(session.message_count).toBe(0);

    const unknown = await createSession(request, { project_id: 'nope-1435' });
    await expectApiError(unknown, 422, 'reference_not_found', ['project_id']);

    // Exactly the AC request: profile_id alone.
    const profile = await createSession(request, { profile_id: 'hr-assistant' });
    const body = await expectApiError(profile, 422, 'validation_error', ['profile_id']);
    expect(JSON.stringify(body.error.details)).toContain('profile_id');
  });

  test('TC-1435-004 Reader creating a session on a project it cannot read is refused', async ({ playwright }) => {
    // OQ-1435-02: the error code for a project outside the reader's access is not stated,
    // so only the refusal is asserted (any 4xx that is not 201).
    const admin = await playwright.request.newContext({ baseURL: config.apiBaseUrl });
    const foreign = await createForeignProject(admin);
    try {
      const response = await createSession(admin, { title: 'Foreign project 1435', project_id: foreign.projectId });
      expect(response.status()).toBeGreaterThanOrEqual(400);
      expect(response.status()).toBeLessThan(500);
      await expectMatchesSchema(await response.json(), 'Error');
    } finally {
      await deleteForeignProject(admin, foreign);
      await admin.dispose();
    }
  });

  // ---- AC2 (Langfuse trace lookup deliberately not covered)
  test('CHAT_TC_002 AC2 classic answer: [n] markers and citations match one-to-one, usage reports classic mode', async ({
    request
  }) => {
    const sessionId = await newChatSession(request);
    const answer = await answerOf(await complete(request, { session_id: sessionId, message: QUESTION, mode: 'classic' }));

    await expectMatchesSchema(answer, 'ChatCompletionResponse');

    // Stored in the control database: the question then the answer, the answer's id and trace, and the session's project.
    const rows = await storedMessages(pg, sessionId);
    expect(rows.map((row) => row.role), 'the exchange is stored as user, then assistant').toEqual(['user', 'assistant']);
    const stored = rows[1];
    expect(stored.message_id, 'the stored assistant message is the completion').toBe(answer.completion_id);
    expect(stored.content).toBe(answer.answer);
    expect(stored.mode).toBe('classic');
    expect(stored.trace_id).toBe(answer.trace_id);
    expect(await storedSessionProject(pg, sessionId), 'the session row is scoped to the project').toBe(project.projectId);
    expect(answer.completion_id).toBeTruthy();
    expect(answer.session_id).toBe(sessionId);
    expect(answer.mode).toBe('classic');
    expect(typeof answer.answer).toBe('string');
    expect(typeof answer.trace_id).toBe('string');
    expect(answer.trace_id.length).toBeGreaterThan(0);

    expect(answer.usage.mode).toBe('classic');
    expect(answer.usage.reasoning).toBe('off');
    for (const field of ['steps', 'prompt_tokens', 'completion_tokens', 'reasoning_tokens', 'cost_usd'] as const) {
      expect(typeof answer.usage[field], `usage.${field} is a number`).toBe('number');
    }

    expect(answer.citations.length, 'the answer carries citations').toBeGreaterThan(0);
    for (const citation of answer.citations) {
      expect(typeof citation.n).toBe('number');
      expect(typeof citation.chunk_id).toBe('string');
      expect(typeof citation.document_id).toBe('string');
      expect(typeof citation.title).toBe('string');
      expect(typeof citation.snippet).toBe('string');
      expect(citation).toHaveProperty('url');
      expect(citation).toHaveProperty('page');
    }

    const numeric = (a: number, b: number) => a - b;
    const markers = [...new Set([...answer.answer.matchAll(/\[(\d+)\]/g)].map((m) => Number(m[1])))].sort(numeric);
    const citationNumbers = [...new Set(answer.citations.map((c) => c.n))].sort(numeric);
    expect(markers, 'every [n] in the answer has a citation and vice versa').toEqual(citationNumbers);
  });

  test('TC-1435-007 Every citation chunk belongs to the requested project', { tag: '@rbac' }, async ({ request }) => {
    // The ingestion documents are an editor endpoint; a token is only needed when auth is enforced.
    test.skip(
      !hasToken('editor') && (await isRbacEnforced(request)),
      'editor token not configured; needed to read the project ingestion documents'
    );
    const sessionId = await newChatSession(request);
    const answer = await answerOf(await complete(request, { session_id: sessionId, message: QUESTION, mode: 'classic' }));
    expect(answer.citations.length, 'the answer carries citations to check').toBeGreaterThan(0);

    const projectDocuments = await projectDocumentIds(request, project.projectId);
    if (projectDocuments.size === 0) {
      test.skip(true, `no ingestion documents in project ${project.projectId} to resolve citation owners`);
    }
    for (const citation of answer.citations) {
      expect(
        projectDocuments.has(citation.document_id),
        `citation [${citation.n}] (chunk ${citation.chunk_id}) is not stored under project ${project.projectId}`
      ).toBe(true);
    }
  });

  // ---- AC3
  test('CHAT_TC_003 AC3 instant mode answers; a one-off question with project_ids and no session is answered', async ({
    request
  }) => {
    const sessionId = await newChatSession(request);
    const instant = await answerOf(await complete(request, { session_id: sessionId, message: QUESTION, mode: 'instant' }));
    expect(instant.mode).toBe('instant');
    expect(instant.usage.mode).toBe('instant');

    const oneOff = await answerOf(await complete(request, { message: QUESTION, project_ids: [project.projectId] }));
    expect(oneOff.session_id, 'a one-off question has no session').toBeNull();
    expect(typeof oneOff.answer).toBe('string');
  });

  // ---- AC4
  test('CHAT_TC_004a AC4 history has 4 messages, newest first', async ({ request }) => {
    const sessionId = await newChatSession(request);
    await answerOf(await complete(request, { session_id: sessionId, message: QUESTION, mode: 'classic' }));
    await answerOf(
      await complete(request, { session_id: sessionId, message: 'Which candidates know Kubernetes?', mode: 'classic' })
    );

    const items = await getHistory(request, sessionId);
    expect(items.map((m) => m.role)).toEqual(['assistant', 'user', 'assistant', 'user']);
  });

  test('CHAT_TC_004b AC4 history is private to its creator; another reader gets 404', { tag: '@rbac' }, async ({ request }) => {
    // Without enforced auth every token is the same principal, so "another reader" does not exist.
    test.skip(!(await isRbacEnforced(request)), 'auth is not enforced in this environment (auth_mode=none)');
    test.skip(!hasToken('other-reader'), 'HARBORRAG_V2_OTHER_READER_API_TOKEN not configured');
    const sessionId = await newChatSession(request);

    const other = await call(request, 'GET', `${SESSIONS}/${sessionId}/messages`, { caller: 'other-reader' });
    await expectApiError(other, 404, 'not_found');
  });

  test('TC-1435-012 Newest message matches the last completion (completion_id, answer, citations, trace_id)', async ({
    request
  }) => {
    const sessionId = await newChatSession(request);
    const completion = await answerOf(await complete(request, { session_id: sessionId, message: QUESTION, mode: 'classic' }));

    const newest = (await getHistory(request, sessionId))[0];
    expect(newest, 'history has a newest message').toBeDefined();
    expect(newest.role).toBe('assistant');
    expect(newest.message_id).toBe(completion.completion_id);
    expect(newest.content).toBe(completion.answer);
    expect(newest.citations).toEqual(completion.citations);
    expect(newest.trace_id).toBe(completion.trace_id);
  });

  // ---- AC5
  test('CHAT_TC_005 AC5 invalid message length, mode, reasoning, project_ids and session are refused', async ({
    request
  }) => {
    const sessionId = await newChatSession(request);

    const empty = await complete(request, { session_id: sessionId, message: '' });
    const emptyBody = await expectApiError(empty, 422, 'validation_error', ['message']);
    expect(JSON.stringify(emptyBody.error.details)).toContain('message');

    const tooLong = await complete(request, { session_id: sessionId, message: 'a'.repeat(MAX_MESSAGE_LENGTH + 1) });
    const longBody = await expectApiError(tooLong, 422, 'validation_error', ['message']);
    expect(JSON.stringify(longBody.error.details)).toContain('message');

    const advanced = await complete(request, { session_id: sessionId, message: QUESTION, mode: 'advanced' });
    await expectApiError(advanced, 422, 'mode_unavailable', ['mode']);

    const reasoning = await complete(request, { session_id: sessionId, message: QUESTION, reasoning: 'high' });
    await expectApiError(reasoning, 422, 'validation_error', ['reasoning']);

    const otherProject = await complete(request, {
      session_id: sessionId,
      message: QUESTION,
      project_ids: ['other-project-1435']
    });
    const projectBody = await expectApiError(otherProject, 422, 'validation_error', ['project_ids']);
    expect(JSON.stringify(projectBody.error.details)).toContain('project_ids');

    const unknownSession = await complete(request, { session_id: 'ses_nope', message: QUESTION });
    await expectApiError(unknownSession, 404, 'not_found');
  });

  test('TC-1435-015 Message of 8,000 characters is accepted', async ({ request }) => {
    test.setTimeout(90_000); // a long prompt can take the model longer than the default 30 s
    const sessionId = await newChatSession(request);
    const message = `${QUESTION} `.padEnd(MAX_MESSAGE_LENGTH, 'x');
    expect(message.length).toBe(MAX_MESSAGE_LENGTH);

    const answer = await answerOf(await complete(request, { session_id: sessionId, message, mode: 'classic' }));
    expect(answer.session_id).toBe(sessionId);
  });

  test('TC-1435-018 reasoning off is accepted; reasoning high is refused (422)', async ({ request }) => {
    const sessionId = await newChatSession(request);

    const high = await complete(request, { session_id: sessionId, message: QUESTION, reasoning: 'high' });
    await expectApiError(high, 422, 'validation_error', ['reasoning']);

    const off = await complete(request, { session_id: sessionId, message: QUESTION, mode: 'classic', reasoning: 'off' });
    const answer = await answerOf(off);
    expect(answer.session_id).toBe(sessionId);
    expect(answer.usage.reasoning).toBe('off');
  });

  test('TC-1435-021 Whitespace-only message', async ({ request }) => {
    // OQ-1435-03: the workbook accepts either outcome (refused as empty, or accepted),
    // so this asserts only that one of them holds.
    const sessionId = await newChatSession(request);
    const response = await complete(request, { session_id: sessionId, message: '   ' });

    if (response.status() === 422) {
      await expectApiError(response, 422, 'validation_error', ['message']);
      return;
    }
    const answer = await answerOf(response);
    expect(typeof answer.answer).toBe('string');
  });

  test('TC-1435-036 One-off question with an unknown project gives 422 reference_not_found (OQ-1435-04)', async ({
    request
  }) => {
    // OQ-1435-04: the error code is marked "to confirm"; asserting the stated 422 reference_not_found.
    const response = await complete(request, { message: QUESTION, project_ids: ['nope-1435'] });
    await expectApiError(response, 422, 'reference_not_found', ['project_ids']);
  });

  test('TC-1435-038 stream true with an unsupported mode returns 422 as JSON, not an event stream', async ({
    request
  }) => {
    const sessionId = await newChatSession(request);
    const response = await complete(request, { session_id: sessionId, message: QUESTION, mode: 'advanced', stream: true });
    await expectApiError(response, 422, 'mode_unavailable', ['mode']);
    expect(response.headers()['content-type']).toContain('application/json');
    expect(response.headers()['content-type']).not.toContain('text/event-stream');
  });

  // ---- AC6
  test('CHAT_TC_006 AC6 a session on an empty project answers 409 no_indexed_content without storing messages', async ({
    request
  }) => {
    const projectId = uniqueId('chat-empty');
    const project = await call(request, 'PUT', `/v1/admin/projects/${projectId}`, {
      caller: 'admin',
      data: { project_name: 'Empty chat project' }
    });
    expect(project.status()).toBe(201);

    try {
      const created = await createSession(request, { title: 'Empty', project_id: projectId });
      expect(created.status()).toBe(201);
      const sessionId = (await created.json()).session_id;

      const response = await complete(request, { session_id: sessionId, message: QUESTION });
      await expectApiError(response, 409, 'no_indexed_content');

      expect(await getHistory(request, sessionId)).toHaveLength(0);
      expect(await storedMessages(pg, sessionId), 'no message row is written for the refused completion').toHaveLength(0);
    } finally {
      await call(request, 'DELETE', `/v1/admin/projects/${projectId}`, { caller: 'admin' });
    }
  });

  test('CHAT_TC_011 AC6 a second completion while a stream is open in the same session is 409 session_busy', async ({
    request
  }) => {
    test.setTimeout(90_000);
    const sessionId = await newChatSession(request);
    // The chat endpoints allow 2 requests per second ("over the chat limit of 2 requests per second", 429): let the
    // window of the session call pass so the first request below is not the one that gets refused.
    await new Promise((resolve) => setTimeout(resolve, 1_200));
    const { headers } = applyAuth({
      auth: 'reader',
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' }
    });
    // The server runs the model first and sends the whole stream afterwards (the response starts a few seconds
    // in), so the first request is still being processed when the second one arrives. The first request is not
    // awaited; Node fetch is used because `request.fetch` would retry a 429 and read the whole body.
    const first = fetch(new URL(COMPLETIONS, config.apiBaseUrl), {
      method: 'POST',
      headers: headers as Record<string, string>,
      body: JSON.stringify({ session_id: sessionId, message: QUESTION, mode: 'classic', stream: true })
    })
      .then(async (response) => ({ status: response.status, body: await response.text() }))
      .catch((error: unknown) => ({ status: 0, body: String(error) }));
    await new Promise((resolve) => setTimeout(resolve, 1_000));

    const second = await complete(request, { session_id: sessionId, message: QUESTION, mode: 'classic' });
    const secondBody = await second.json();
    if (secondBody.error?.code === 'no_indexed_content') {
      await first;
      skipNoIndexedContent(project);
    }
    if (second.status() !== 409) {
      const early = await Promise.race([first, new Promise<null>((resolve) => setTimeout(() => resolve(null), 100))]);
      throw new Error(
        `second request was ${second.status()}, expected 409 session_busy; the first request ${
          early ? `had already ended as ${early.status}: ${early.body.slice(0, 160)}` : 'was still running'
        }`
      );
    }
    await expectMatchesSchema(secondBody, 'Error');
    expect(secondBody.error?.code).toBe('session_busy');

    const firstResult = await first;
    expect(firstResult.status, firstResult.body.slice(0, 200)).toBe(200);
    expect(await getHistory(request, sessionId), 'the refused request stored nothing: one exchange only').toHaveLength(2);
    expect(await storedMessages(pg, sessionId), 'one exchange in the database').toHaveLength(2);
  });

  test.fixme('CHAT_TC_010 AC6 with the LLM provider unreachable a completion returns 503 llm_unavailable as JSON (also with stream true) and stores no assistant message', async () => {
    // Needs the LLM provider to be taken down for the test window.
  });

  // ---- AC7
  test('CHAT_TC_007 AC7 stream: text/event-stream, events in order, JSON data lines', async ({ request }) => {
    const sessionId = await newChatSession(request);
    const frames = await streamFrames(request, project, sessionId);
    const names = frames.map((f) => f.event);

    for (const frame of frames) {
      expect(frame.data, `data of ${frame.event} is JSON (got: ${frame.raw})`).toBeDefined();
    }

    expect(names[0]).toBe('run.started');
    expect(names[names.length - 1]).toBe('run.completed');

    const first = (name: string) => names.indexOf(name);
    const last = (name: string) => names.lastIndexOf(name);

    expect(first('retrieval.results'), 'retrieval.results is sent').toBeGreaterThan(0);
    expect(first('message.delta'), 'at least one message.delta').toBeGreaterThan(-1);
    expect(first('citation'), 'at least one citation event').toBeGreaterThan(-1);
    expect(first('usage'), 'usage is sent').toBeGreaterThan(-1);

    expect(first('retrieval.results')).toBeLessThan(first('message.delta'));
    expect(last('message.delta')).toBeLessThan(first('citation'));
    expect(last('citation')).toBeLessThan(first('usage'));
    expect(first('usage')).toBeLessThan(first('run.completed'));
    expect(first('run.started')).toBe(last('run.started'));
    expect(first('run.completed')).toBe(last('run.completed'));
  });

  test('TC-1435-026 Event ids increase monotonically', async ({ request }) => {
    // The id format is not stated in the workbook (Derived); the trailing number of each id is compared.
    const sessionId = await newChatSession(request);
    const frames = await streamFrames(request, project, sessionId);

    expect(frames.length).toBeGreaterThan(1);
    for (const frame of frames) {
      expect(frame.id, `frame ${frame.event} carries an id`).toBeDefined();
    }
    const sequence = frames.map(eventSequence);
    for (let index = 1; index < sequence.length; index += 1) {
      expect(sequence[index], `id of frame ${index} follows the id before it`).toBeGreaterThan(sequence[index - 1]);
    }
  });

  test('TC-1435-027 Joined message.delta text equals the stored answer; run.completed.completion_id exists in history', async ({
    request
  }) => {
    const sessionId = await newChatSession(request);
    const frames = await streamFrames(request, project, sessionId);

    const streamedText = frames
      .filter((frame) => frame.event === 'message.delta')
      .map((frame) => (frame.data as { content?: string }).content ?? '')
      .join('');
    expect(streamedText.length).toBeGreaterThan(0);

    const completed = frames.find((frame) => frame.event === 'run.completed');
    const completionId = (completed?.data as { completion_id?: string } | undefined)?.completion_id;
    expect(completionId, 'run.completed carries a completion_id').toBeTruthy();

    const stored = (await getHistory(request, sessionId)).find((message) => message.message_id === completionId);
    expect(stored, 'the completion_id is in the session history').toBeDefined();
    expect(streamedText).toBe(stored?.content);
  });

  // ---- AC8
  test('CHAT_TC_008 AC8 same Idempotency-Key and body returns the same answer once; a different body with that key is 422', async ({
    request
  }) => {
    const sessionId = await newChatSession(request);
    const key = uniqueId('idem-1435');
    const body = { session_id: sessionId, message: QUESTION, mode: 'classic' };
    const headers = { 'Idempotency-Key': key };

    const first = await answerOf(await complete(request, body, { headers }));
    const secondResponse = await complete(request, body, { headers });
    expect(secondResponse.status()).toBe(200);
    const second = (await secondResponse.json()) as Completion;
    expect(second, 'the retry returns the stored answer unchanged').toEqual(first);

    // One model call, one stored exchange: the history holds a single user + assistant pair.
    const afterRetry = await getHistory(request, sessionId);
    expect(afterRetry.map((m) => m.role)).toEqual(['assistant', 'user']);

    const changed = await complete(request, { ...body, message: 'A different question 1435' }, { headers });
    const changedBody = await expectApiError(changed, 422, 'validation_error', ['Idempotency-Key']);
    expect(JSON.stringify(changedBody.error.details)).toContain('Idempotency-Key');
    expect(await getHistory(request, sessionId), 'the refused request stored nothing').toHaveLength(2);
    const rowsAfterRetry = await storedMessages(pg, sessionId);
    expect(rowsAfterRetry, 'the retry and the refusal write one exchange in the database').toHaveLength(2);
    expect(
      rowsAfterRetry.filter((row) => row.message_id === first.completion_id),
      'the completion is stored once'
    ).toHaveLength(1);
  });

  // ---- AC9
  test('CHAT_TC_009 AC9 a third request while two are in flight for one principal is 429 rate_limited', async ({
    request
  }) => {
    test.setTimeout(120_000);
    const sessions = [
      await newChatSession(request),
      await newChatSession(request),
      await newChatSession(request)
    ];

    // The in-flight cap is 2 per principal (config), and a request holds its slot while the model runs (several
    // seconds). The first two are started without waiting for them. They are 1.2 s apart so the separate limit of
    // 2 requests per second is not reached. The refusal names limit_kind max_inflight (not the per-second limit).
    // Creating the sessions above uses the same 2-requests-per-second window, so wait it out before the first
    // completion; otherwise the first completion is refused by the per-second limit and never holds a slot.
    await new Promise((resolve) => setTimeout(resolve, 1_200));
    const first = startStreamingCompletion(sessions[0]);
    await new Promise((resolve) => setTimeout(resolve, 1_200));
    const second = startStreamingCompletion(sessions[1]);
    await new Promise((resolve) => setTimeout(resolve, 1_200));

    // A 409 from the first request (no indexed content) returns at once, before the third is sent.
    const early = await Promise.race([first, Promise.resolve(null)]);
    if (early?.status === 409) skipNoIndexedContent(project);

    const third = await startStreamingCompletion(sessions[2]);
    expect(third.status, 'the third request is refused while two are in flight').toBe(429);
    const thirdBody = JSON.parse(third.body);
    await expectMatchesSchema(thirdBody, 'Error');
    expect(thirdBody.error.code).toBe('rate_limited');
    expect(thirdBody.error.details, 'the refusal is the in-flight cap for the user scope').toMatchObject({
      limit_kind: 'max_inflight',
      limit_scope: 'user'
    });
    expect(third.headers.get('retry-after'), '429 carries Retry-After').toBeTruthy();

    // The first two were admitted. When they finish, their slots are free again.
    const [firstResult, secondResult] = await Promise.all([first, second]);
    if (firstResult.status === 409) skipNoIndexedContent(project);
    expect(firstResult.status).toBe(200);
    expect(secondResult.status).toBe(200);

    await expect
      .poll(async () => (await startStreamingCompletion(sessions[2])).status, {
        timeout: 30_000,
        intervals: [1_000, 2_000, 3_000]
      })
      .toBe(200);
  });

  // ---- AC10 (list my sessions)

  test('CHAT_TC_012 AC10 list my sessions: newest first, each item a Session with message_count', async ({
    request
  }) => {
    const scope = await listScope(request, project.projectId);
    try {
      const a = await makeSession(request, scope, 'AC10 session A');
      const b = await makeSession(request, scope, 'AC10 session B');

      const response = await listSessions(request, scope, { limit: 20 });
      expect(response.status()).toBe(200);
      const page = (await response.json()) as SessionPage;
      await expectMatchesSchema(page, 'SessionList');
      expect(page.items.slice(0, 2).map((item) => item.session_id), 'newest first: [B, A]').toEqual([b, a]);
      if (scope.exact) {
        expect(page.items, 'only the principal\'s own sessions').toHaveLength(2);
        expect(page.next_cursor).toBeNull();
      }
      for (const item of page.items.slice(0, 2)) {
        expect(item).toMatchObject({ project_id: scope.projectId, profile_id: null, message_count: 0 });
        expect(typeof item.title).toBe('string');
        expect(Number.isNaN(Date.parse(item.created_at)), 'created_at is a date').toBe(false);
        expect(Number.isNaN(Date.parse(item.updated_at)), 'updated_at is a date').toBe(false);
      }
      expect(page.items[0].title).toBe('AC10 session B');
      expect(page.items[1].title).toBe('AC10 session A');
    } finally {
      await scope.done();
    }
  });

  test('CHAT_TC_013 AC10 list my sessions: limit=1 returns only B with a cursor; the cursor returns A', async ({
    request
  }) => {
    const scope = await listScope(request, project.projectId);
    try {
      const a = await makeSession(request, scope, 'AC10 session A');
      const b = await makeSession(request, scope, 'AC10 session B');

      const first = await listSessions(request, scope, { limit: 1 });
      expect(first.status()).toBe(200);
      const firstPage = (await first.json()) as SessionPage;
      expect(firstPage.items.map((item) => item.session_id)).toEqual([b]);
      expect(firstPage.next_cursor, 'a further page exists').toBeTruthy();

      const second = await listSessions(request, scope, { limit: 1, cursor: firstPage.next_cursor ?? undefined });
      expect(second.status()).toBe(200);
      const secondPage = (await second.json()) as SessionPage;
      expect(secondPage.items.map((item) => item.session_id)).toEqual([a]);
      if (scope.exact) expect(secondPage.next_cursor, 'A is the last session').toBeNull();
    } finally {
      await scope.done();
    }
  });

  test('CHAT_TC_014 AC10 list my sessions: limit=0 (or negative) is 422 validation_error naming limit', async ({
    request
  }) => {
    for (const limit of [0, -1]) {
      const response = await call(request, 'GET', SESSIONS, { caller: 'reader', query: { limit } });
      const body = await expectApiError(response, 422, 'validation_error', ['limit']);
      expect(JSON.stringify(body.error), `limit=${limit} is named in the error`).toContain('limit');
    }
  });

  test('CHAT_TC_015 AC10 list my sessions: another reader\'s session is not in the list', { tag: '@rbac' }, async ({ request }) => {
    // Without enforced auth every token is the same principal, so "another reader" does not exist.
    test.skip(!(await isRbacEnforced(request)), 'auth is not enforced in this environment (auth_mode=none)');
    test.skip(!hasToken('other-reader'), 'HARBORRAG_V2_OTHER_READER_API_TOKEN not configured');
    const own = await newChatSession(request, 'AC10 own session');
    const foreignResponse = await createSession(
      request,
      { title: 'AC10 other reader session', project_id: project.projectId },
      'other-reader'
    );
    expect(foreignResponse.status()).toBe(201);
    const foreignId = (await foreignResponse.json()).session_id as string;

    const response = await call(request, 'GET', SESSIONS, { caller: 'reader', query: { limit: 100 } });
    expect(response.status()).toBe(200);
    const ids = ((await response.json()) as SessionPage).items.map((item) => item.session_id);
    expect(ids).toContain(own);
    expect(ids, 'the other reader\'s session is not listed').not.toContain(foreignId);
  });
});
