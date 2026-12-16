# MCP Tools

Look up the tools HarborRAG offers to AI assistants, IDEs and agents, what
each one takes and returns, and the order to call them in. The
[Model Context Protocol](https://modelcontextprotocol.io/) (MCP) is an open
standard that lets such a client discover and call tools on a server. The
HarborRAG MCP server, `harborrag-mcp` from the `harborrag-mcp-server` package,
exposes twelve read-only tools that search and read your indexed content. Every
call runs for the HarborRAG key the client presents, reads only what that key's
grants cover, passes the same policy checks and is written to an audit log.

Start with the [MCP quick start](setup-and-integration.md), or go straight to
[client setup](clients.md), [server operations](server-operations.md), or
[search and HarborRAG Explorer](search-and-explorer.md).

## Tools

A few terms used below:

- A **tenant** is an isolated workspace. Every tool except `whoami` and
  `describe_graph` reads one tenant: the one its optional `tenant_id` names, or
  else the key's own tenant. A key whose grants reach every tenant must name
  one. `tenant_id` holds at most 128 characters and is never `*`.
- A **chunk** is one indexed passage of a document; its `chunk_id` is what
  you pass to `fetch_evidence` to read and cite it.
- **Evidence** is source text you may cite. Graph records only help you
  navigate between documents and entities.

The ranges below are the effective values of the shipped
`config/mcp/server.yaml`; a deployment can lower them per tool or per tenant.
Every tool except `whoami` and `describe_graph` also takes the optional
`tenant_id` described above.

| Tool | Required arguments | Optional arguments | Returns |
| --- | --- | --- | --- |
| `vector_search` | `query` | `top_k` (1–20, default 5), `lane` (`dense`/`sparse`/`hybrid`, default `hybrid`), `filters`, `include_content` (default true), `score_threshold` (0.0–1.0); `mode` other than `flat`, `observe_graph` and `facet.*` filters are refused ([below](#graph-options-are-refused)) | Matching chunks the key may read, retrieval diagnostics and cost availability |
| `fetch_evidence` | `items[].chunk_id` (1–10 items) | Expected document and version IDs per item | Canonical text, a citation locator, and `available`/`unavailable`/`output_limit` per item; a chunk outside the key's grants is `unavailable`, like an unknown one |
| `get_document_context` | `document_id` | Expected version, one anchor (chunk or section path), `cursor`, `limit` (1–10), `include_outline` | `document_title`, ordered chunks, and a cursor bound to the tenant, principal and version |
| `list_sources` | None | Source IDs, connector types, `cursor`, `limit` (1–20) | Refused in this release |
| `describe_graph` | None | None | `ok`, `versions`, `layers` and `properties` of the graph model |
| `graph_triplet_search` | At least one of `subject`, `predicate`, `object` | `limit` (1–20, default 10) | Refused with `forbidden: forbidden` |
| `graph_subgraph_search` | `start_node` | Relation types, depth (1–4), nodes (1–20), direction | Refused with `forbidden: forbidden` |
| `graph_path_search` | `start_node`, `end_node` | Relation types, depth (1–4), paths (1–5), direction | Refused with `forbidden: forbidden` |
| `resolve_graph_nodes` | `selector` | Source IDs, entity types, `limit` (1–10) | Refused with `forbidden: forbidden` |
| `list_documents` | None | `cursor`, `limit` (1–20) | Refused in this release |
| `find_entities` | `query` | `facets`, `source_ids`, `limit` (1–20, default 10) | Refused with `forbidden: forbidden` |
| `whoami` | None | None | The key's caller, the same body `GET /v1/me` returns: `principal_id`, `caller_kind`, `user_id`, `key_id`, `tenant_id`, `group_ids`, `grants`, `role` and `legacy_owner`, the old owner of a key moved from an earlier release or else `null`. IDs only, never names or emails |

What the catalog leaves out:

- Chat is **not** an MCP tool. It is the HarborRAG HTTP API at
  `/v1/chat/completions`; see [Chat](../../chat/README.md).
- Ingestion is controlled through the CLI or the authenticated HTTP API, never
  through MCP.
- A separate server, `harborrag-mcp-ui`, offers the interactive
  [Explorer](search-and-explorer.md#explorer-mcp-ui-server): a UI that helps
  people search, read and trace the corpus, rather than an evidence source for
  models.

The server also sends clients that show server-level `instructions` a short
guide to which tool fits which question.

## When a tool call fails

A failed call carries an error code that says whose problem it is. Over MCP the
call returns an error result whose text starts with the code, such as
`no_indexed_content: No content has been ingested yet, so there is nothing to search`.
Called from Python, a tool returns `ok: false`, an `error` message and the same
code as `error_code`.

| `error_code` | Meaning | What to do |
| --- | --- | --- |
| `invalid_request` | An argument is wrong; the message says which. | Fix the argument and call again. |
| `query_too_broad` | A graph query outlived the store's deadline, and the tool's arguments can narrow it. | Narrow it as the message suggests. |
| `not_enabled` | The deployment has not turned this feature on, such as entity search. | Use another tool, or ask the operator. |
| `no_indexed_content` | Nothing has been ingested for this tenant yet. | Ingest a source, then search again. |
| `not_configured` | The server has no backend for this tool. | Ask the operator; retrying does not help. |
| `backend_unavailable` | A store or model the tool needs failed or timed out. | Retry later; the operator sees the cause in the server logs. |

The message never contains stored content, store names or provider details. A
call refused before the tool runs because an argument breaks the tool's schema
carries no code; its message says what to fix. Only `not_configured` and
`backend_unavailable` count toward the server's error rate.

### Access refusals

The access check runs before the tool. Its refusal reaches an MCP client as an
error result whose text is the outcome and a fixed message, and never says more,
so a tenant or document outside your grants reads exactly like one that does not
exist:

| Text | Meaning | What to do |
| --- | --- | --- |
| `unauthenticated: invalid API key` | The call has no HarborRAG key, or its key is malformed, unknown, wrong, revoked or expired. The owner token gets this answer too, because it reads no data. | Present a valid key. |
| `not_found: not found` | The tenant the call names lies outside the key's grants, or does not exist. | Name a tenant your grants reach, or leave `tenant_id` out. |
| `forbidden: forbidden` | The key's role is too low for the tool, or the tool reads the knowledge graph, which is closed in this release. | Use another tool, or ask an admin for a higher role. |
| `unavailable: permissions could not be read; retry later` | The server could not read the permission store. | Retry later; the operator sees the cause in the server logs. |
| `tenant_required: tenant_id is required` | The key's grants reach every tenant, and the call names none. | Pass `tenant_id`. |

`whoami` shows the tenant, groups and grants the server sees for your key. Each
server process keeps a key's permissions for at most 60 seconds, so a revoked
key or a changed grant takes effect within that time.

## Defaults and limits

Each deployment sets tool defaults and limits in
[`config/mcp/server.yaml`](../../../../config/mcp/server.yaml); see
[Tool configuration](tool-configuration.md#tool-configuration). The shipped
file sets `vector_search` `top_k` to 5 and leaves `observe_graph` off. To see
the values a tenant actually gets, read `GET /api/tools?tenant_id=<tenant>` on
the server's HTTP transport.

- For compact discovery, call `vector_search` with `include_content: false`,
  then fetch the chunks you choose with `fetch_evidence`.
- `vector_search` reports `cost.status: unavailable` until embedding and
  reranking cost telemetry is available; an unknown charge is never reported
  as zero. Document, evidence and graph reads claim no model charges.
- Every metadata and content read checks publication and permissions again
  after reading.
- Cursors are scoped to the tenant and principal and live in process memory,
  so a server restart invalidates them. An agent's cursors stay valid for the
  lifetime of its tool provider, normally one run.

Every tool call needs a HarborRAG key: the bearer token over HTTP, or
`HARBORRAG_MCP_API_KEY` for a stdio server; see
[Connect an MCP client](clients.md). Changing the server's configuration needs
the owner token, which reads no data; see
[Give MCP clients a HarborRAG key](server-operations.md#tenant-bound-reader-keys-and-shared-corpus-access).
Each credential may also send at most 10 requests per second and run 4 at once,
by default; a request over a limit is refused before any tool runs. See
[Request limits](server-operations.md#request-limits).

## Evidence workflow

1. Call `whoami` when you do not know which tenant and sources your key reads.
2. Call `vector_search` to find candidate chunks for a question.
3. Call `fetch_evidence` on the chunk IDs you want to cite. It checks
   publication, permissions and any expected document or version again, so it
   also verifies a citation.
4. Call `get_document_context` when you need the ordered text around a chunk,
   or the document title.

The graph tools navigate between documents and entities; they never replace
source evidence. In this release they, `find_entities` and the listing tools
refuse every call, and `describe_graph` still explains the graph model. The
rest of this section describes the graph tools for when they reopen.

Graph selectors take three exact forms:

- a `node_key`
- a `provider_id`
- an exact, complete title (`exact_title`), matched case-insensitively and never partially;
  chunk nodes have no title

In practice, pass a `chunk_id` from `vector_search`, which is also its `Chunk`
node key, or call `resolve_graph_nodes` and pass a returned `node_key`.
Duplicate titles stay explicitly ambiguous.

`graph_triplet_search` also accepts `predicate` alone. A predicate is a
relation type, not a node, so you can list every relationship of one type
without holding a node.

## Graph contract discovery

`describe_graph({})` returns a static description of the graph model:

- `ok`: always `true`.
- `versions`: the structural, semantic and ontology schema versions.
- `layers`: the node kinds and projected relation types.
- `properties`: property names for common nodes, document-owned nodes,
  `Chunk`, `Entity` and `RELATES`.

It does not query a tenant or return live graph statistics. Semantic and
ontology properties describe the declared contract, not a promise that every
node or relation stores them. Selector rules, traversal limits and defaults
belong to each tool's input schema. The tool takes no arguments.

<a name="observe_graph-returns-an-empty-observation" id="observe_graph-returns-an-empty-observation"></a>

## Graph options are refused

The knowledge graph is closed in this release. `vector_search` refuses
`mode: local_semantic`, `observe_graph: true` and any filter on a `facet.*`
field with `forbidden: forbidden`, before any search runs. Leave them out:
`mode: flat` and the other filters search the passages your key may read.

## Policy and audit status

`McpServer` records every call attempt and its outcome, validates each declared
JSON schema, and enforces argument, result-count and output-size budgets.
Every call passes these steps in order:

1. **Caller**: the call's caller comes from its HarborRAG key, never from the
   arguments. A call without a usable key is refused as `unauthenticated`.
2. **Access check**: a `tenant_id` of `*` or longer than 128 characters is
   refused. Then the key's grants decide the tenant, which replaces the
   `tenant_id` argument, and the projects and sources the call may read.
3. **Capability check**: a tool the configuration disables is refused, and
   every tool declares `read`; nothing else is registered. The separate
   Explorer server calls the reader tools through this same pipeline.
4. **Argument budget**: a ceiling on the size of the serialized arguments.
5. **Schema validation**: the declared JSON schema, with
   `additionalProperties: false`. `filters` cannot carry a `tenant_id` to reach
   another tenant.
6. **Execution**: the tool reads only what the access check allowed.
7. **Result budgets**: ceilings on the result count and the serialized output.
8. **Audit**: an owner-only JSONL record of the principal, a *digest* of the
   arguments, and the outcome. Raw query text and keys are never written.

Network transports must use an authentication provider. Local stdio opens no
network listener, and it acts for the key in `HARBORRAG_MCP_API_KEY`: without a
valid one it [refuses to start](server-operations.md#start-up-refusals).

## Call the tools from Python

An application or test can run the same server in process; see
[Use from Python](tool-configuration.md#use-from-python).

## Next

- [MCP quick start](setup-and-integration.md): start the server, connect
  Claude Desktop, Cursor or VS Code, issue HarborRAG keys, configure the tools.
- [Chat](../../chat/README.md): the HTTP chat API.
- [Troubleshooting](../../troubleshooting/README.md): when a client cannot
  connect.
