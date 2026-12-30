import { apiRequestError, HarborChatStreamError } from "./errors.js";
import type { HarborClientOptions, HarborRequestOptions } from "./options.js";
import type { components } from "./schema.js";
import { parseSse } from "./sse.js";

type Schemas = components["schemas"];
type CompletionBody = Schemas["ChatCompletionRequest"];

/** The completion body without ``stream``; ``mode`` and ``reasoning`` fall back to the server defaults. */
export type ChatCompletionRequest =
  Omit<CompletionBody, "stream" | "mode" | "reasoning"> &
  Partial<Pick<CompletionBody, "mode" | "reasoning">>;
export type ChatCompletionResponse = Schemas["ChatCompletionResponse"];
export type ChatCitation = Schemas["Citation"];
export type ChatUsage = Schemas["Usage"];

export interface ChatRequestOptions extends HarborRequestOptions {
  /** Sent as Idempotency-Key: a retry with the same key and body within 24 h returns the stored result. */
  idempotencyKey?: string;
}

export type ChatStreamEvent =
  | { event: "run.started"; data: { session_id: string | null; mode: string; replayed: boolean } }
  | { event: "retrieval.results"; data: { citations: ChatCitation[] } }
  | { event: "message.delta"; data: { content: string } }
  | { event: "citation"; data: ChatCitation }
  | { event: "usage"; data: ChatUsage }
  | { event: "run.completed"; data: ChatCompletionResponse }
  // TODO(a future release, documented as Breaking): drop these three — 2.0.1 renamed
  // the wire events (run.started, message.delta, run.completed) and this client emits
  // both names for one transition release so 2.0.0 code keeps working. Remove alongside
  // LEGACY_EVENT_NAMES and the aliasing in streamCompletion below.
  /** @deprecated Since 2.0.1. Use `"run.started"`; removed in a future release (documented as Breaking). */
  | { event: "response.started"; data: { session_id: string | null; mode: string; replayed: boolean } }
  /** @deprecated Since 2.0.1. Use `"message.delta"`; removed in a future release (documented as Breaking). */
  | { event: "response.output_text.delta"; data: { content: string } }
  /** @deprecated Since 2.0.1. Use `"run.completed"`; removed in a future release (documented as Breaking). */
  | { event: "response.completed"; data: ChatCompletionResponse };

const PROGRESS_EVENTS = new Set(["run.started", "message.delta"]);
/** Events 2.0.0 had no equivalent for; passed straight through, no deprecated alias. */
const PASSTHROUGH_EVENTS = new Set(["retrieval.results", "citation", "usage"]);
/** Events that end a stream: the completion, or the server's ``error`` with its ``code``. */
const TERMINAL_EVENTS = new Set(["run.completed", "error"]);

/**
 * 2.0.1 renamed these; each still goes out once more under its 2.0.0 name.
 * TODO(a future release, documented as Breaking): remove.
 */
const LEGACY_EVENT_NAMES: Record<string, string> = {
  "run.started": "response.started",
  "message.delta": "response.output_text.delta",
  "run.completed": "response.completed",
};
const CANONICAL_EVENT_NAMES = new Map(
  Object.entries(LEGACY_EVENT_NAMES).map(([current, legacy]) => [legacy, current]),
);
let warnedAboutLegacyNames = false;

/**
 * One more copy of ``event``, under its 2.0.0 name, for a caller still on that contract.
 * TODO(a future release, documented as Breaking): delete this generator,
 * ``LEGACY_EVENT_NAMES`` and the deprecated members of ``ChatStreamEvent`` once 2.0.0
 * clients are gone.
 */
function* legacyAlias(
  event: "run.started" | "message.delta" | "run.completed",
  data: Record<string, unknown>,
): Generator<ChatStreamEvent, void, undefined> {
  if (!warnedAboutLegacyNames) {
    warnedAboutLegacyNames = true;
    console.warn(
      "@harborrag/api-client: chat stream events response.started/response.output_text.delta/" +
      "response.completed are deprecated since 2.0.1; use run.started/message.delta/run.completed. " +
      "The old names are removed in a future release (documented as Breaking).",
    );
  }
  yield { event: LEGACY_EVENT_NAMES[event], data } as ChatStreamEvent;
}

/** Per-request chat methods; readers, buffers and cancellation are never shared between calls. */
export function createChatMethods(options: HarborClientOptions) {
  const doFetch = options.fetchImpl ?? fetch;

  async function fetchCompletion(
    path: string,
    body: ChatCompletionRequest & { stream: boolean },
    stream: boolean,
    requestOptions: ChatRequestOptions,
  ): Promise<Response> {
    requestOptions.signal?.throwIfAborted();
    const headers = new Headers(requestOptions.headers);
    headers.set("Accept", stream ? "text/event-stream" : "application/json");
    headers.set("Content-Type", "application/json");
    if (requestOptions.tenant) headers.set("X-Tenant-Id", requestOptions.tenant);
    if (requestOptions.idempotencyKey) headers.set("Idempotency-Key", requestOptions.idempotencyKey);
    const token = await options.getToken?.();
    requestOptions.signal?.throwIfAborted();
    if (token) headers.set("Authorization", `Bearer ${token}`);
    const response = await doFetch(`${options.baseUrl.replace(/\/+$/, "")}${path}`, {
      method: "POST",
      headers,
      body: JSON.stringify(body),
      signal: requestOptions.signal,
    });
    if (!response.ok) throw await apiRequestError(response);
    return response;
  }

  async function completeChat(
    request: ChatCompletionRequest,
    requestOptions: ChatRequestOptions = {},
  ): Promise<ChatCompletionResponse> {
    return (await (await fetchCompletion(
      "/v1/chat/completions", { ...request, stream: false }, false, requestOptions,
    )).json()) as ChatCompletionResponse;
  }

  async function* streamCompletion(
    path: string,
    request: ChatCompletionRequest,
    requestOptions: ChatRequestOptions = {},
  ): AsyncGenerator<ChatStreamEvent, void, undefined> {
    const response = await fetchCompletion(
      path, { ...request, stream: true }, true, requestOptions,
    );
    if (!response.headers.get("content-type")?.toLowerCase().startsWith("text/event-stream")) {
      await response.body?.cancel();
      throw new HarborChatStreamError("invalid_content_type", "Expected a text/event-stream response");
    }
    if (response.body === null) {
      throw new HarborChatStreamError("missing_body", "The response has no event stream");
    }
    for await (const frame of parseSse(response.body, requestOptions.signal)) {
      const event = CANONICAL_EVENT_NAMES.get(frame.event) ?? frame.event;
      if (
        !PROGRESS_EVENTS.has(event) &&
        !PASSTHROUGH_EVENTS.has(event) &&
        !TERMINAL_EVENTS.has(event)
      ) {
        continue;
      }
      let data: Record<string, unknown>;
      try {
        const parsed: unknown = JSON.parse(frame.data);
        if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error();
        data = parsed as Record<string, unknown>;
      } catch {
        throw new HarborChatStreamError("invalid_event", "The server returned an invalid JSON event");
      }
      if (event === "error") {
        throw new HarborChatStreamError(
          typeof data.code === "string" ? data.code : "stream_error",
          typeof data.message === "string" ? data.message : "The server ended the stream with an error",
        );
      }
      if (event === "run.completed") {
        if (typeof data.completion_id !== "string" || typeof data.answer !== "string") {
          throw new HarborChatStreamError("invalid_event", "The completion event is missing its answer");
        }
        yield { event, data: data as unknown as ChatCompletionResponse };
        yield* legacyAlias(event, data);
        return;
      }
      if (PROGRESS_EVENTS.has(event)) {
        yield { event, data } as ChatStreamEvent;
        yield* legacyAlias(event as "run.started" | "message.delta", data);
      } else if (PASSTHROUGH_EVENTS.has(event)) {
        yield { event, data } as ChatStreamEvent;
      }
    }
    throw new HarborChatStreamError("stream_incomplete", "The stream ended before run.completed");
  }

  function streamChat(request: ChatCompletionRequest, requestOptions: ChatRequestOptions = {}) {
    return streamCompletion("/v1/chat/completions", request, requestOptions);
  }

  return { completeChat, streamChat };
}
