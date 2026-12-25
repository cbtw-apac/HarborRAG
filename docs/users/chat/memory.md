# Conversation memory

Look up what a chat turn remembers, who can read a chat session, and how history
is stored, browsed and erased. A **session** is a
conversation that keeps its history; an **exchange** is one question and its
answer. Each chat turn in a session sends the model the latest **three completed
exchanges** of that session. Older messages stay stored and can be browsed;
leaving them out of a prompt does not erase them.

For the request and response contract, see [Chat](README.md).

## Identity and scope

Sessions are stored and looked up by `(tenant, user_id, session_id)`:

- `user_id` is the person behind the key, or `group:<id>` for a service key. All of a
  person's keys reach the same sessions, and a key moved from an earlier release keeps
  its old owner, such as `user-alex`.
- The caller's `principal_id` is kept for the audit trail.
- Another user in the same tenant cannot open the session, even with its ID; it
  answers `404`, the same as an unknown session.
- HTTP never takes a user ID from the request body or query.

The `harborrag chat` CLI and application-service calls that pass no user also
use `DEFAULT_USER`. Direct SDK callers can pass an explicit user. Tenant
authorization applies in every case.

Sessions stored under the shared `DEFAULT_USER` identity by an authenticated
deployment before keys named their callers need a trusted owner mapping
before they can be given to individual people; the API never shows them to
every user.

## Which history is used

Before the model is called, the server reads the newest three complete
exchanges of the session, oldest first, then adds the current question once.
It leaves out:

- Unanswered user messages and assistant messages without a question.
- Partial or empty answers.
- Exchanges whose answer the history would show redacted to the asking key; see
  [Redacted answers](#redacted-answers). The question is left out with its answer. The
  classic-mode scope check reads the same three exchanges and sends each such answer
  empty.

The model's context budget may keep fewer exchanges. If history cannot be read,
the turn continues with an empty window and the log records identifiers, never
message content.

Retrieval always searches the raw question, in both modes. Chat completions do
not run rolling summaries, query rewriting, long-term recall or fact
extraction, and 2.0.0 has no SDK call that does: see
[Removed memory settings](#removed-memory-settings).

## Persistence and titles

A completion in a session stores the question and its answer together, in one
write, once the answer is complete. The answer is stored with its `mode`,
`trace_id` and numbered citations, under the `message_id` that the completion
returns as `completion_id`.

Nothing is stored when the turn fails: an unreachable model
(`503 llm_unavailable`) or a refused request leaves the history as it was. If
the store cannot keep an answer, the completion fails with `503` rather than
return an answer that history does not hold. A one-off question, asked without
`session_id`, is never stored.

A session starts with no title. After its first stored exchange, the server
titles it with up to ten words of the question, capped at 80 characters, with
no model call. Competing workers cannot overwrite each other's title. A
rename through the SDK, including clearing the title, always wins over the
automatic title.

Messages from 1.x agent runs read back as plain user and assistant messages:
their tool-call steps were removed on upgrade, and their empty assistant steps
are left out of history and of `message_count`.

Sessions live in the control database that `HARBORRAG_CONTROL_DB_URL` points
at. Give every API replica the same PostgreSQL control database. A development
or test composition that wires no persistent conversation store falls back to
an in-memory store that is lost on restart and is not shared between
processes.

## Browse sessions and history

List your sessions with a HarborRAG key, then read one session's messages:

```bash
curl "http://127.0.0.1:8000/v1/chat/sessions?limit=20&q=rollout" \
  --header "Authorization: Bearer $TOKEN"

curl "http://127.0.0.1:8000/v1/chat/sessions/<session-id>/messages?limit=20" \
  --header "Authorization: Bearer $TOKEN"
```

Replace `<session-id>` with a `session_id` from the first call. A key whose
grants span every tenant also sends `--header "X-Tenant-Id: <tenant>"`.

Both lists answer `{"items": [...], "next_cursor": null}`:

- They return 20 rows by default and accept `limit` from 1 to 100.
- A non-null `next_cursor` is passed back as `cursor` for the next page.
- Sessions come newest activity first; `q` keeps the sessions whose title
  contains it, ignoring case.
- Messages come newest first. Each carries `message_id`, `session_id`, `role`,
  `content`, `mode`, `citations`, `trace_id`, `feedback`, `created_at` and
  `redacted`. A user message has `mode: null`, `citations: []` and `trace_id: null`.
- An answer cut short by a dropped stream is left out, and `message_count`
  counts the messages the history returns.

### Redacted answers

Each answer is stored with a fingerprint of the part of the tenant the asking key could
read. The history shows an answer whole only to a key whose access in the tenant has
the same fingerprint now, and which can still read every document the answer cites. Any
other answer comes back with `content: ""`, `citations: []` and `redacted: true`:

- An answer stored before 2.1.0 has no fingerprint, so it always comes back redacted.
- Any change to what the key may read in the tenant redacts the answers made before it,
  a widened grant included. Answers made after the change show whole.
- A grant change reaches the history within the access cache time,
  `HARBORRAG_ACCESS_CACHE_TTL_SECONDS`, at most 60 seconds.
- An answer that cites a document HarborRAG no longer serves comes back redacted to every
  key, a tenant-wide one included. That is so once the document's connection or project
  has been removed, with or without `purge=true`, or an ingestion has retired the document
  because its source no longer has it. The answer shows again once the same connection
  ingests the document again. A document that is only updated redacts nothing.
- Only the documents an answer cites count. An answer that repeats text of a removed
  document without citing it stays readable, for example a later answer in the same
  session that built on an earlier one.
- Redacting hides an answer and does not delete it. To delete the stored text, erase the
  user's history; see [Erase a user's history](#erase-a-users-history).
- A redacted answer keeps its `message_id`, `mode` and `trace_id`. Your own questions
  are never redacted.
- A new turn in the session does not send a redacted answer to the model either; see
  [Which history is used](#which-history-is-used).

Renaming and deleting a session over HTTP, and the `/v1/memory/*` routes, are
removed in 2.0.0 and answer `404`; they return with the v2.1 session and memory
endpoints.

## Erase a user's history

2.0.0 has no HTTP route or CLI command that erases history. From Python,
`MemoryAdministrationService.erase_user` in `harborrag_runtime.memory.administration`
erases everything kept for one user in one tenant:

- every chat session of the user, with its messages, title and session memories,
  whether or not it produced a memory;
- session memories left by sessions that are already gone;
- the user's own memories, and the project and tenant memories the user wrote;
- every stored completion request of the user, with or without a session,
  including the stored answers that make retries safe.

It returns an `ErasureReport`, whose `as_dict()` gives the counts `memories`,
`index_points`, `sessions`, `conversation_messages_cleared` and
`completion_requests`. 2.0.0 writes no memories itself; `memories` counts the
ones earlier releases stored.

A 2.0.0a2 application that called `HarborRAG().memory.extract` also stored a vector for
each memory it extracted, in the tenant's `{storage_namespace_prefix}_{tenant_id}_memories`
Qdrant collection, such as `harborrag_DEFAULT_memories`. A vector holds the memory's
embedding and owner IDs, not its text. `erase_user` deletes those vectors only when the
service is given the memory index, a `QdrantMemoryIndex` from
`harborrag_adapters.repositories.vector`, as `index`; without it, `index_points` stays 0
and the vectors remain. 2.0.0 never reads that collection, so you can also delete the
whole collection in Qdrant to remove every such vector at once.

While a session of the user is answering a turn, the erasure fails with a
conflict (`HarborConflictError`); run it again once the turn ends. An erasure
that fails partway can be run again, and it finishes what is left.

## Removed memory settings

2.0.0 removes the SDK memory facade, `HarborRAG.memory`, with its summaries,
recall, query rewriting and fact extraction, and every `HARBORRAG_MEMORY_*`
setting that configured it. The environment variables are ignored, and as
`memory_*` keys under `runtime:` in `harborrag.yaml` or an SDK configuration
file they are refused. Delete them from both.

## See also

- [Chat](README.md): the request and response contract, and the
  [migration notes](README.md#migration) for clients and databases from
  earlier releases.
- [Limits and accounting](limits.md): deadlines, capacity, retries and usage.
