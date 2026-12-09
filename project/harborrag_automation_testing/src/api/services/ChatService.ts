import { expect, test, type APIRequestContext, type APIResponse } from '@playwright/test';
import { config } from '../../config/env';
import { QUESTION } from '../../data/factories/chat/ChatPayloads';
import { applyAuth } from '../clients/BaseApiClient';
import { call } from '../clients/V2ApiClient';
import { parseSse } from '../../utils/sse-events';
import type { ChatCaller, Completion, HistoryMessage, OpenStream, SseFrame } from '../models/ChatModels';
import { createForeignProject, deleteForeignProject, type ChatProject } from './ChatProject';
import { isRbacEnforced } from './ConnectionsService';

/**
 * Chat API calls and helpers shared by the chat suites (HARBORRAG-1435).
 * Calls go through the v2 client (`V2ApiClient.call`), so the token and 429 retry follow the role map.
 */

export const SESSIONS = '/v1/chat/sessions';
export const COMPLETIONS = '/v1/chat/completions';
export const INGESTIONS = '/v1/admin/ingestions';

// ---------------------------------------------------------------- calls

export function createSession(
  request: APIRequestContext,
  body: Record<string, unknown>,
  caller: ChatCaller = 'reader'
): Promise<APIResponse> {
  return call(request, 'POST', SESSIONS, { caller, data: body });
}

export function complete(
  request: APIRequestContext,
  body: Record<string, unknown>,
  options: { caller?: ChatCaller; headers?: Record<string, string> } = {}
): Promise<APIResponse> {
  return call(request, 'POST', COMPLETIONS, {
    caller: options.caller ?? 'reader',
    headers: options.headers,
    data: body
  });
}

/** Creates a session on a project and returns its id. Expects 201. */
export async function newSession(
  request: APIRequestContext,
  projectId: string,
  title = 'Go candidates in Hanoi'
): Promise<string> {
  const response = await createSession(request, { title, project_id: projectId });
  expect(response.status()).toBe(201);
  return (await response.json()).session_id as string;
}

/** Messages of a session, newest first. Expects 200. */
export async function getHistory(
  request: APIRequestContext,
  sessionId: string,
  caller: ChatCaller = 'reader'
): Promise<HistoryMessage[]> {
  const response = await call(request, 'GET', `${SESSIONS}/${sessionId}/messages`, { caller });
  expect(response.status()).toBe(200);
  return ((await response.json()) as { items: HistoryMessage[] }).items;
}

// ---------------------------------------------------------- no indexed content

/** Skips (or, with REQUIRE_INDEXED=1, fails) because the project has no indexed content. Never returns. */
export function skipNoIndexedContent(project: ChatProject): never {
  const reason = `chat project has no indexed content (409 no_indexed_content): ${project.note ?? 'no reason recorded'}`;
  if (process.env.REQUIRE_INDEXED === '1') throw new Error(`${reason}; REQUIRE_INDEXED=1`);
  test.skip(true, reason);
  throw new Error(reason); // unreachable: test.skip(true) stops the test
}

/** Asserts a 409 is no_indexed_content, then skips. Any other 409 fails. */
export async function skipOnNoIndexedContent(response: APIResponse, project: ChatProject): Promise<never> {
  const body = await response.json();
  expect(body.error?.code, 'a 409 on the fixture project must be no_indexed_content').toBe('no_indexed_content');
  return skipNoIndexedContent(project);
}

/** Returns the parsed 200 completion; skips on 409 no_indexed_content; fails on anything else. */
export async function answered(response: APIResponse, project: ChatProject): Promise<Completion> {
  if (response.status() === 409) return skipOnNoIndexedContent(response, project);
  expect(response.status()).toBe(200);
  return (await response.json()) as Completion;
}

// ---------------------------------------------------------------- streaming

function tryParseJson(value: string): unknown {
  try {
    return JSON.parse(value);
  } catch {
    return undefined;
  }
}

/** Parses an SSE body into frames (id, event, data). Comment lines and frames without an event name are dropped. */
export function parseSseFrames(text: string): SseFrame[] {
  return parseSse(text)
    .filter((event) => (event.event ?? '') !== '')
    .map((event) => ({
      id: event.id,
      event: event.event ?? '',
      data: tryParseJson(event.data),
      raw: event.data
    }));
}

/** Numeric part of an SSE event id ("12", "evt_12" -> 12). */
export function eventSequence(frame: SseFrame): number {
  const value = Number(/(\d+)$/.exec(frame.id ?? '')?.[1]);
  expect(Number.isFinite(value), `id "${frame.id}" of ${frame.event} ends in a number`).toBe(true);
  return value;
}

/** Streams a classic completion and returns its frames; skips when the project has no indexed content. */
export async function streamFrames(
  request: APIRequestContext,
  project: ChatProject,
  sessionId: string
): Promise<SseFrame[]> {
  const response = await complete(request, {
    session_id: sessionId,
    message: QUESTION,
    mode: 'classic',
    stream: true
  });
  if (response.status() === 409) return skipOnNoIndexedContent(response, project);
  expect(response.status()).toBe(200);
  expect(response.headers()['content-type']).toContain('text/event-stream');
  return parseSseFrames(await response.text());
}

/**
 * Opens a streaming completion and keeps it open. `request.fetch` reads the whole
 * body, so held-open streams use Node fetch. No 429 retry here on purpose: the 429 is the behaviour under test.
 * Resolves once the first chunk arrived (the stream is established) or the server answered non-200.
 */
export async function openStream(sessionId: string, caller: ChatCaller = 'reader'): Promise<OpenStream> {
  const controller = new AbortController();
  const { headers } = applyAuth({
    auth: caller,
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' }
  });
  const response = await fetch(new URL(COMPLETIONS, config.apiBaseUrl), {
    method: 'POST',
    headers: headers as Record<string, string>,
    body: JSON.stringify({ session_id: sessionId, message: QUESTION, mode: 'classic', stream: true }),
    signal: controller.signal
  });
  if (response.status === 200) {
    const first = await response.body!.getReader().read();
    expect(first.done, 'the stream sent at least one chunk').toBe(false);
  }
  return { response, close: () => controller.abort() };
}

/**
 * Sends a streaming completion and resolves with its status, headers and whole body once the server finishes.
 * Unlike `call`, a 429 is not retried, and the promise is not awaited by the caller until it is needed, so
 * several requests can be in flight at once (AC9 counts in-flight requests per principal).
 */
export async function startStreamingCompletion(
  sessionId: string,
  caller: ChatCaller = 'reader'
): Promise<{ status: number; headers: Headers; body: string }> {
  const { headers } = applyAuth({
    auth: caller,
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' }
  });
  const response = await fetch(new URL(COMPLETIONS, config.apiBaseUrl), {
    method: 'POST',
    headers: headers as Record<string, string>,
    body: JSON.stringify({ session_id: sessionId, message: QUESTION, mode: 'classic', stream: true })
  });
  return { status: response.status, headers: response.headers, body: await response.text() };
}

// ---------------------------------------------------------------- ingestion lookup

/** Every document id stored by an ingestion of the project (public API has no chunk lookup). */
export async function projectDocumentIds(request: APIRequestContext, projectId: string): Promise<Set<string>> {
  const documentIds = new Set<string>();
  let runCursor: string | undefined;
  do {
    const runs = await call(request, 'GET', INGESTIONS, {
      caller: 'editor',
      query: { project_id: projectId, limit: 100, cursor: runCursor }
    });
    expect(runs.status()).toBe(200);
    const runPage = (await runs.json()) as { items: Array<{ ingestion_id: string }>; next_cursor: string | null };

    for (const run of runPage.items) {
      let documentCursor: string | undefined;
      do {
        const documents = await call(request, 'GET', `${INGESTIONS}/${run.ingestion_id}/documents`, {
          caller: 'editor',
          query: { limit: 100, cursor: documentCursor }
        });
        expect(documents.status()).toBe(200);
        const documentPage = (await documents.json()) as {
          items: Array<{ document_id: string }>;
          next_cursor: string | null;
        };
        for (const document of documentPage.items) documentIds.add(document.document_id);
        documentCursor = documentPage.next_cursor ?? undefined;
      } while (documentCursor);
    }
    runCursor = runPage.next_cursor ?? undefined;
  } while (runCursor);
  return documentIds;
}

// ---------------------------------------------------------------- session listing

/**
 * Where the list-sessions tests make their sessions. With auth not enforced every caller is one principal that
 * already owns the sessions of earlier runs, so "exactly [B, A]" only holds in a tenant of its own. With auth
 * enforced the token fixes the tenant, so the default one is used and only the relative order is checked.
 */
export type ListScope = {
  headers: Record<string, string> | undefined;
  projectId: string;
  exact: boolean;
  done: () => Promise<void>;
};

export async function listScope(request: APIRequestContext, defaultProjectId: string): Promise<ListScope> {
  if (await isRbacEnforced(request)) {
    return { headers: undefined, projectId: defaultProjectId, exact: false, done: async () => undefined };
  }
  const foreign = await createForeignProject(request, 'chat-list');
  return {
    headers: { 'X-Tenant-Id': foreign.tenant },
    projectId: foreign.projectId,
    exact: true,
    done: () => deleteForeignProject(request, foreign)
  };
}

export async function makeSession(request: APIRequestContext, scope: ListScope, title: string): Promise<string> {
  const response = await call(request, 'POST', SESSIONS, {
    caller: 'reader',
    headers: scope.headers,
    data: { title, project_id: scope.projectId }
  });
  expect(response.status()).toBe(201);
  return (await response.json()).session_id as string;
}

export function listSessions(
  request: APIRequestContext,
  scope: ListScope,
  query: Record<string, string | number | undefined>
): Promise<APIResponse> {
  return call(request, 'GET', SESSIONS, { caller: 'reader', headers: scope.headers, query });
}
