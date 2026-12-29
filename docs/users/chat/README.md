# Chat

Ask a question about your indexed content, over HTTP or with the
`harborrag chat` command, and get an answer that cites its sources. HarborRAG
first retrieves the passages that match the question, then asks a chat model
to answer from them; each `[n]` in the answer points to one of those passages,
called a **citation**. Ask inside a **session** to keep a conversation going,
or leave the session out for a one-off question.

This page is the reference for the chat routes and the CLI command. The other
chat pages cover [which model answers](models.md),
[what a session remembers](memory.md) and
[limits, retries and cost](limits.md). AI agents and IDEs query HarborRAG
through the [MCP tools](../detailed-guides/mcp-server/README.md) instead.

## Before you start

- A running HarborRAG with at least one ingested source. The
  [Quick Start](../../getting-started/quick-start.md) gets you there. With
  nothing ingested, a question answers `409 no_indexed_content` and no model
  is called.
- A configured chat model; see [Chat models](models.md).
- For the CLI, a checkout whose `env/.env.api` carries the two corpus-mode
  lines; see [Ask from the CLI](#ask-from-the-cli).
- The API address. On the development stack the API listens on
  `http://127.0.0.1:8000`; `scripts/deployment/dev.sh up` starts it together
  with the services it needs.

## Ask a one-off question

A one-off question searches the whole tenant and is not stored:

```bash
curl --fail-with-body http://127.0.0.1:8000/v1/chat/completions \
  --header 'Content-Type: application/json' \
  --data '{"message":"Explain HarborRAG in one paragraph."}'
```

You should get a JSON answer with `answer`, `citations` and `usage`; see
[Read the answer](#read-the-answer).
If `citations` is empty although content is ingested, check the API's corpus access
mode. The shipped `env-example/.env.api.example` sets `tenant_shared`; a deployment
created from an older template has no such lines and runs `source_acl`. See
[Troubleshooting](../troubleshooting/README.md#retrieval-chat-and-mcp).

The development stack runs with `HARBORRAG_AUTH_MODE=none` and needs no
credential. With authentication on, add `--header 'Authorization: Bearer <token>'`;
the route needs the `reader` role. The tenant (the isolated workspace whose
content is searched) comes from the credential, or from an
`X-Tenant-Id: <tenant>` header when the credential holds several tenants.

Each session belongs to one signed user in one tenant; see
[Identity and scope](memory.md#identity-and-scope).

## Ask in a session

Create a session with `POST /v1/chat/sessions` (see
[Manage sessions](#manage-sessions)), then send its `session_id` with each
question. The `Idempotency-Key` header makes the request safe to retry
([Retry safely](#retry-safely)):

```bash
curl --fail-with-body http://127.0.0.1:8000/v1/chat/completions \
  --header 'Content-Type: application/json' \
  --header 'Idempotency-Key: 5f0c2b1e-8d4a-4c3e-9f7b-1a2b3c4d5e6f' \
  --data '{"session_id":"<session-id>","message":"Which services does the DEMO-1 design change?"}'
```

| Request field | Default | Meaning |
| --- | --- | --- |
| `message` | Required | The question, 1 to 8,000 characters, not only whitespace |
| `session_id` | Omitted | One of your sessions; leave it out for a one-off question |
| `mode` | `classic` | `classic` or `instant`; `advanced` and `auto` are `422 mode_unavailable` until v2.1.0 |
| `reasoning` | `off` | Only `off` until v2.1.0; anything else is `422 validation_error` |
| `project_ids` | Omitted | One-off questions only: retrieval reads only these projects' connections |
| `connections` | Omitted | Connection refs (`<project_id>/<connection_id>`) to narrow retrieval to |
| `filters` | Omitted | A `Filter`; see [Filter retrieval](#filter-retrieval) |
| `stream` | `false` | `true` answers with Server-Sent Events (SSE) |

The full request and response schemas are in the API's OpenAPI document at
`/openapi.json`, browsable at `/docs`.

What a turn may read:

- A session reads only its own project's connections, so `project_ids` in a
  session is `422 validation_error` on field `project_ids`.
- A connection outside that scope is `422 connection_out_of_scope`, and an
  unknown project or connection is `422 reference_not_found`.
- A session with no project, or a one-off question with no `project_ids`,
  reads the whole tenant.

## Read the answer

```json
{
  "completion_id": "msg_5d2e",
  "session_id": "ses_9a1c",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
  "mode": "classic",
  "answer": "DEMO-11 describes how to deploy the worker on Kubernetes [1].",
  "citations": [
    {
      "n": 1,
      "chunk_id": "chk_9f31",
      "document_id": "doc_4411",
      "title": "DEMO-11 Roll out the worker on Kubernetes",
      "snippet": "Deploy the worker as a Kubernetes Deployment with two replicas...",
      "url": "https://your-company.atlassian.net/browse/DEMO-11",
      "page": null
    }
  ],
  "usage": {"mode": "classic", "reasoning": "off", "steps": 1, "prompt_tokens": 3120,
            "completion_tokens": 284, "reasoning_tokens": 0, "cost_usd": 0.0041,
            "citations_dropped": 0}
}
```

- `completion_id` is the `message_id` the answer is stored under in the
  session's history, which returns the same `content`, `citations` and
  `trace_id`. A one-off question has `session_id: null` and is not stored.
- `trace_id` is the request's trace ID (`X-Trace-Id`); the turn's model calls
  carry it into telemetry.
- `answer` cites sources as `[n]`, one number per bracket. Citations are
  numbered from 1 in the order the answer first cites them, and every citation
  is cited. A bracket the model writes is rewritten only when every number in it
  names a retrieved passage: a list or range such as `[1, 3]` or `[2-3]` becomes
  `[1][3]` or `[2][3]`. A bracket that looks like a citation but names no
  retrieved passage, such as `[9]` when fewer than nine were found, is removed
  and counted in `usage.citations_dropped`. Every other bracket stays as
  written: a year such as `[2024]`, anything with the number 0 (`[0, 1]`), a
  list glued to a word (`m[1, 2]`), and anything inside inline code or a code
  block.
- Each citation names its `chunk_id` (the passage), `document_id` and
  `title`, a `snippet` of the passage of up to about 300 characters, and `url`
  or `page` when the source has one. `document_kind`, `document_version_id`,
  `source_item_id` and `section_path` say what kind of document it is, which
  version was indexed, which source item it came from and under which headings.
- `usage` adds up every model call of the turn: the `classic` scope check and
  the answer. `steps` counts the retrieval steps, and `cost_usd` is `null` when
  any of those calls has no known price. See
  [Usage and cost](limits.md#usage-and-cost).

A session is titled automatically after its first exchange; see
[Persistence and titles](memory.md#persistence-and-titles).

## Choose a mode

| Mode | Model calls | Retrieval mode |
| --- | --- | --- |
| `classic` | A request-scope check, then the answer | `local_semantic` while `HARBORRAG_CHAT_RETRIEVAL_GRAPH_SEARCH` is on, else `flat` |
| `instant` | The answer only | `flat` |

Apart from that, both modes retrieve with the same settings. The `classic`
scope check is a model call that allows questions about indexed knowledge,
relevant source code, and the conversation:

- An unrelated creation request, for example "write a Python snake game", gets
  an ordinary `200` answer explaining the assistant's scope, with no citations
  and no answer call; its `usage` is the scope check's.
- "Find and explain the snake implementation in our repository" remains a
  valid search.
- The check is model-based, not an authorization boundary. Malformed check
  output fails closed with `503`.

`instant` skips the check, so it never refuses that way. The CLI and SDK run
the same pipeline.

## Handle errors

| Status | `code` | When |
| --- | --- | --- |
| `404` | `not_found` | The session does not exist or is not yours |
| `409` | `session_busy` | Another answer is being written in the session, or the first request with this `Idempotency-Key` is still running |
| `409` | `no_indexed_content` | Nothing is published in the session's or the question's projects; no model is called |
| `409` | `invalid_state` | The request with this `Idempotency-Key` failed; retry with a new key |
| `422` | `validation_error`, `reference_not_found`, `mode_unavailable`, `connection_out_of_scope` | See the request fields above |
| `429` | `rate_limited` | A rate or concurrency limit refused the request; see [Request rates and concurrency](limits.md#request-rates-and-concurrency) |
| `503` | `llm_unavailable` | No chat model is configured, the provider is down, or it answered nothing; nothing is stored |
| `503` | `dependency_unavailable` | A store or retrieval is down; `details.dependency` names it when known. If the answer was generated but could not be stored, nothing is returned or stored |
| `504` | `deadline_exceeded` | The completion ran past `HARBORRAG_API_REQUEST_TIMEOUT_SECONDS`; see [Deadlines](limits.md#deadlines) |

A completion in a busy session is refused at once rather than queued.

## Retry safely

Send an `Idempotency-Key` header, 1 to 128 characters, to make a retry safe:
within 24 hours the same key and body return the stored answer with no second
model call. When a key stays free after a failure and when it needs replacing
is in [Retry without duplicates](limits.md#retry-without-duplicates).

## Filter retrieval

`filters` takes `{"and": [...]}` of conditions `{"field", "op", "value"}`:

- `eq` or `in` on an indexed evidence field, such as `document_kind` or
  `labels`;
- `gt`, `gte`, `lt` or `lte` on a number field (`fields.<key>`); the evidence
  fields above match exactly and take no range;
- `source_scope_id` takes source scope IDs, never numbers;
- `connection` with `eq` or `in` and connection refs, which narrows like
  `connections`.

`or`, nested filters and the other operators are `422 validation_error` on
field `filters` in this release. The indexed fields and the `fields.<key>`
naming are listed in
[Filter keys for `vector_search`](../detailed-guides/mcp-server/search-and-explorer.md#filter-keys-for-vector_search).

## Stream the answer

`"stream": true` answers with `text/event-stream`: `run.started`
(`session_id`, `mode`, `replayed`), `retrieval.results` with the passages
found, numbered by retrieval rank (a preview, not the final citation list),
one `message.delta` per piece of the answer as the model generates it, one
`citation` per source in its final citation order, `usage`, then
`run.completed` with the same body as JSON. Validation, session admission and retrieval
failures return an HTTP error before the stream opens. After retrieval,
the server sends heartbeat comments while waiting for model output, including
the first token. A model failure or timeout after the stream opens ends it
with a numbered `error` event. The stream deadline includes admission time.
Use `stream: false` for deployments without model streaming support.

## Retrieval and models

Chat searches the raw question with hybrid retrieval, which combines dense
(embedding) and sparse (keyword) matching, within the connections the turn may
read. With `HARBORRAG_CHAT_RETRIEVAL_GRAPH_SEARCH` on, a `classic` turn
retrieves in `local_semantic` mode, which adds passages found by a bounded
graph expansion around the first hits; it does not return graph records. A
turn narrowed to projects or connections, or given `filters`, keeps `flat`
retrieval and does not widen its results through the graph. The prompt
separates conversation context from document evidence and tells the model to
cite only the sources it uses.

| Setting | Default | Purpose |
| --- | --- | --- |
| `HARBORRAG_CHAT_RETRIEVAL_TOP_K` | `5` | Requested retrieval candidates; applies until `retrieval.top_k` is overridden for the session's project or the tenant ([Runtime settings](../configuration/runtime-settings.md)) |
| `HARBORRAG_CHAT_RETRIEVAL_GRAPH_SEARCH` | `false` | `local_semantic` retrieval, with bounded graph expansion, in `classic` mode |
| `HARBORRAG_CHAT_RETRIEVAL_MIN_RELEVANCE` | `0.0` | Optional evidence relevance threshold, compared with the retrieval similarity, never the rerank score |

`retrieval.top_k` and `retrieval.rerank` are read on every turn, at the level of
the session's project, or of the one project a one-off question names, else the
tenant; a change applies without a restart. With `retrieval.rerank` on, chat
retrieves a pool of four times `top_k` passages (at most 100), reorders it with
the rerank model of the model catalog, which must have a `rerank` section, and
keeps the first `top_k`; see
[Rerank chat retrieval](../configuration/runtime-settings.md#rerank-chat-retrieval).
Results without a relevance score are kept. Prompt budgets can leave out whole
passages and older exchanges of the three-exchange window.

Chat answers with the `chat` family of `config/models/models.yaml`. HTTP and
the CLI use the server-owned `default` prompt; callers cannot supply prompt
paths. See [Chat models](models.md) for the catalog and per-tenant models.

## Manage sessions

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/v1/chat/sessions` | Create a session, optionally titled and scoped to one project |
| GET | `/v1/chat/sessions` | List your chat sessions, newest first; `q` searches titles |
| GET | `/v1/chat/sessions/{session_id}/messages` | Read a session's history, newest first |

The session routes take the tenant from the credential, or from `X-Tenant-Id`
when the credential holds several. Create a session scoped to a project:

```bash
curl --fail-with-body http://127.0.0.1:8000/v1/chat/sessions \
  --header 'Content-Type: application/json' \
  --data '{"title": "Worker rollout questions", "project_id": "<project-id>"}'
```

The `201` response is a `Session`: `session_id` (`ses_…`), `title` (`""` when
untitled), `project_id`, `profile_id` (`null` until v2.1.0), `message_count`,
`created_at` and `updated_at`.

- `project_id` is fixed for the session's life; a project the tenant does not
  have is `422 reference_not_found`.
- `profile_id` is refused with `422 validation_error` until v2.1.0.
- Session routes answer with `Cache-Control: no-store`.
- Another reader's session is `404`, the same as an unknown one.
- Sessions created by the 1.x agent surface are listed with the rest.

Paging, title search and the message fields are in
[Browse sessions and history](memory.md#browse-sessions-and-history).
Renaming and deleting a session come back in v2.1.

## Ask from the CLI

The CLI reads the corpus mode from the API's env file, so it answers from the
same documents as HTTP chat. The shipped `env-example/.env.api.example` sets
`tenant_shared` for every tenant (`*`), and from a repository checkout the CLI
reads exactly these two lines of `env/.env.api` (the file named by `API_ENV_FILE`
when you set it), plus its `HARBORRAG_TENANT_ID` line as the default tenant, and nothing
else in that file:

```bash
HARBORRAG_CORPUS_ACCESS_MODE=tenant_shared
HARBORRAG_CORPUS_SHARED_TENANT_ID=*
```

A variable exported in your shell outranks the file. `*` shares every tenant, so a
tenant picked with `--tenant` also reads its whole corpus. Name one tenant instead
of `*` to share only that tenant; any other then stays on `source_acl`, where a
caller with no source permissions gets no sources. To return every tenant to
`source_acl`, remove both lines from `env/.env.api` and run
`scripts/deployment/dev.sh api`, which recreates the container; a restart keeps the
old values. An `env/.env.api` created from an older template has neither line: add
them, then run the same command. `harborrag doctor` shows the `corpus mode` the CLI
will use for the tenant it acts in.

`harborrag chat` runs the same operation as `POST /v1/chat/completions` with
`stream: false`, in its own process, so it takes the same fields and answers the
same body:

```bash
uv run harborrag chat "Explain HarborRAG in one paragraph." -o json
uv run harborrag chat "Explain the last point." --session-id <session-id> -o json
```

How the command behaves:

- Without `--session-id`, it asks a one-off question: nothing is stored and
  no session is created. `--project-id` limits a one-off question to a
  project; repeat it for more.
- `--session-id` continues a session you created with
  `POST /v1/chat/sessions`; the command cannot create one.
- `--connection-ref PROJECT_ID/CONNECTION_ID` narrows the search to a
  connection; repeat it for more.
- `--mode` is `classic` (the default) or `instant`; `advanced` and `auto`
  pass validation but answer `422 mode_unavailable` until v2.1.0.
- `--tenant` picks the tenant: `HARBORRAG_TENANT_ID`, else the CLI profile's,
  else the `HARBORRAG_TENANT_ID` line of `env/.env.api`, else `DEFAULT`.
- `-o json` prints the completion body, the same as the HTTP answer; in a
  terminal it prints the answer and then one line per citation. An error goes
  to stderr as the HTTP error envelope, with the
  [exit code](../cli-reference/README.md#read-errors-and-exit-codes) of its
  status.

Every option is in the
[CLI command reference](../cli-reference/commands.md#harborrag-chat).

## Migration

This is a breaking HTTP change; stored sessions and history are preserved.
[Upgrading: Chat](../upgrading/2.0.0-reference.md#chat) lists every route, field and event that
changed, including the removed `/v1/agent/*` routes, `max_steps` and
`response.agent.progress`, and the new session and completion shapes. Also
replace these in clients:

- Replace `/v1/conversations` and `/v1/chat/conversations` with
  `/v1/chat/sessions`. The old routes return `404`.
- List responses use `items`, not `conversations`.
- `mode: "agent"` is removed and answers `422`.

Authenticated ownership changes from the shared `DEFAULT_USER` to the
configured signed user claim. Existing authenticated sessions stored under
`DEFAULT_USER` cannot be assigned to individual people automatically: map them
from trusted ownership records, or start fresh sessions. Do not make the old
shared namespace visible to every authenticated user.

Existing control databases must apply migrations `0033` (conversation
sequencing, title state and turn leases), `0034` (completion replay claims)
and `0047` (a session's `project_id`, an answer's `mode`, `trace_id` and
`feedback`) before serving these requests. The control-plane startup runs
migrations; check during deployment that it reaches the current schema.
