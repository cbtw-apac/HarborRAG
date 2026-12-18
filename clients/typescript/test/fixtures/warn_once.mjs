// Run in its own process (see chat.test.mjs) so the module-level "warned once"
// flag in chat.ts starts fresh, regardless of what ran before in the caller's
// process or which tests were selected.
import assert from "node:assert/strict";

import { createHarborClient } from "../../src/index.ts";

const encoder = new TextEncoder();

function frame(event, data) {
  return `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

function byteStream(text) {
  return new ReadableStream({
    start(controller) {
      controller.enqueue(encoder.encode(text));
      controller.close();
    },
  });
}

function sseResponse(body) {
  return new Response(body, { headers: { "Content-Type": "text/event-stream; charset=utf-8" } });
}

const completion = {
  completion_id: "message-1", session_id: null,
  trace_id: "0123456789abcdef0123456789abcdef", mode: "classic", answer: "Hi", citations: [],
  usage: { mode: "classic", reasoning: "off", steps: 1, prompt_tokens: 1, completion_tokens: 1,
    reasoning_tokens: 0, cost_usd: null },
};

const api = createHarborClient({ baseUrl: "https://example.test", fetchImpl: async () =>
  sseResponse(byteStream(
    frame("run.started", { session_id: null, mode: "classic", replayed: false }) +
    frame("run.completed", completion),
  )) });

async function drain() {
  const events = [];
  for await (const event of api.streamChat({ message: "hello" })) events.push(event);
  return events;
}

const warnings = [];
const originalWarn = console.warn;
console.warn = (...args) => warnings.push(args.join(" "));
try {
  await drain();
  await drain();
} finally {
  console.warn = originalWarn;
}

assert.equal(warnings.length, 1, `expected exactly one warning across two streams, got ${warnings.length}`);
assert.match(warnings[0], /response\.completed are deprecated since 2\.0\.1/);
