# MCP Tools

Look up the tools HarborRAG offers to AI assistants, IDEs and agents, what
each one takes and returns, and the order to call them in. The
[Model Context Protocol](https://modelcontextprotocol.io/) (MCP) is an open
standard that lets such a client discover and call tools on a server. The
HarborRAG MCP server, `harborrag-mcp` from the `harborrag-mcp-server` package,
exposes eleven read-only tools that search and read your indexed content. Every
call passes the same policy checks and is written to an audit log.

Start with the [MCP quick start](setup-and-integration.md), or go straight to
[client setup](clients.md), [server operations](server-operations.md), or
[search and HarborRAG Explorer](search-and-explorer.md).

## Tools

A few terms used below:

- A **tenant** is an isolated workspace; every tool except `describe_graph`
  needs its `tenant_id`, and a caller can read only the tenants its token
  allows.
- A **chunk** is one indexed passage of a document; its `chunk_id` is what
  you pass to `fetch_evidence` to read and cite it.
- **Evidence** is source text you may cite. Graph records only help you
  navigate between documents and entities.

The ranges below are the effective values of the shipped
`config/mcp/server.yaml`; a deployment can lower them per tool or per tenant.

| Tool | Required arguments | Optional arguments | Returns |
| --- | --- | --- | --- |
| `vector_search` | `query`, `tenant_id` | `top_k` (1–20, default 5), `lane` (`dense`/`sparse`/`hybrid`, default `hybrid`), `mode` (`flat`/`local_semantic`, default `flat`), `filters`, `observe_graph` (default false; see [below](#observe_graph-returns-an-empty-observation)), `include_content` (default true), `score_threshold` (0.0–1.0) | Matching chunks, retrieval diagnostics and cost availability |
| `fetch_evidence` | `tenant_id`, `items[].chunk_id` (1–10 items) | Expected document and version IDs per item | Canonical text, a citation locator, and `available`/`unavailable`/`output_limit` per item |
| `get_document_context` | `tenant_id`, `document_id` | Expected version, one anchor (chunk or section path), `cursor`, `limit` (1–10), `include_outline` | `document_title`, ordered evidence chunks, and a cursor bound to the tenant, principal and version |
| `list_sources` | `tenant_id` | Source IDs, connector types, `cursor`, `limit` (1–20) | Only the source scopes the caller may read, with freshness metadata; never connection configuration |
| `describe_graph` | None | None | `ok`, `versions`, `layers` and `properties` of the graph model |
| `graph_triplet_search` | `tenant_id`, plus at least one of `subject`, `predicate`, `object` | `limit` (1–20, default 10) | Active canonical subject–predicate–object records |
| `graph_subgraph_search` | `tenant_id`, `start_node` | Relation types, depth (1–4), nodes (1–20), direction | The permitted neighbourhood, at most 40 edges, with completion reasons |
| `graph_path_search` | `tenant_id`, `start_node`, `end_node` | Relation types, depth (1–4), paths (1–5), direction | Permitted bounded paths with stable relation provenance, or an `outcome` that says which node does not exist |
| `resolve_graph_nodes` | `tenant_id`, `selector` | Source IDs, entity types, `limit` (1–10) | Unique, ambiguous or no-match candidates |
| `list_documents` | `tenant_id` | `cursor`, `limit` (1–20) | Active readable documents with title, version, source and chunk count |
| `find_entities` | `tenant_id`, `query` | `facets`, `source_ids`, `limit` (1–20, default 10) | Ranked entities with summary, facets, and evidence chunk IDs for `fetch_evidence` |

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

## Document references

Use the `document` object on each `vector_search` result, available
`fetch_evidence` item and `get_document_context` chunk to group and cite passages.
Search includes it even with `include_content: false`. Pass its `document_id`
and `document_version_id` as `expected_document_id` and
`expected_document_version_id` when fetching a chunk to pin the citation.

| Fields | Meaning |
| --- | --- |
| `document_id`, `document_version_id` | Stable document ID and the indexed version that supplied this passage |
| `document_kind`, `title`, `updated_at` | Document type, display title and source modification time |
| `source_type`, `source_key`, `connection_id` | Connector type, native item key and ingestion connection |
| `project_id` | HarborRAG source scope ID, which can differ from a provider's project ID |
| `url`, `page`, `section_path` | HTTP(S) source link, first page and ordered headings |
| `parent_document_id` | Attachment parent ID when the caller may see it. A retired parent's ID can remain visible while its content is unavailable. |

Each reference includes all fields. Missing values are `null`, and absent
headings are `[]`. Older indexes may lack details such as the title or kind.
Search fills missing source identities when possible. Fetch and context read
the reference from the canonical chunk. The source link and the citation
locator's `uri` omit fragments and retain only page identifiers in the query
(`pageId`, `sourcedoc` and `file`). A rejected link leaves `url` null and
removes `uri` from the locator.

Clients with strict output schemas should accept the new nullable `document`
field. Search requires the key in each result. Unavailable and over-budget
fetch items return `document: null`.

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
call refused before the tool runs, for example because an argument breaks the
tool's schema or the token does not grant the tenant, carries no code; its
message says what to fix. Only `not_configured` and `backend_unavailable` count
toward the server's error rate.

## Defaults and limits

Each deployment sets tool defaults and limits in
[`config/mcp/server.yaml`](../../../../config/mcp/server.yaml); see
[Tool configuration](tool-configuration.md#tool-configuration). The shipped
file sets `vector_search` `top_k` to 5 and leaves `observe_graph` off. To see
the values this file gives a tenant, read `GET /api/tools?tenant_id=<tenant>` on
the server's HTTP transport. A tenant's `retrieval.top_k` runtime setting
replaces the `top_k` default and is not shown there.

- For compact discovery, call `vector_search` with `include_content: false`,
  then fetch the chunks you choose with `fetch_evidence`.
- `vector_search` reports `cost.status: unavailable` until embedding and
  reranking cost telemetry is available; an unknown charge is never reported
  as zero. Document, evidence and graph reads claim no model charges.
- Document listing checks permissions on at most 10,000 documents and loads
  content only for the requested page. A larger readable catalog fails
  explicitly instead of being shown as complete. Every metadata and content
  read checks publication and permissions again after reading.
- Cursors are scoped to the tenant and principal and live in process memory,
  so a server restart invalidates them. They expire after 24 hours.

Over HTTP, tool calls accept `reader` and `owner` tokens that hold the tenant.
Changing the server's configuration needs the `owner` token; see
[Tenant-bound reader keys](server-operations.md#tenant-bound-reader-keys-and-shared-corpus-access).
Each credential may also send at most 10 requests per second and run 4 at once,
by default; a request over a limit is refused before any tool runs. See
[Request limits](server-operations.md#request-limits).

## Evidence and graph workflow

1. Call `list_sources` when you do not know what the corpus holds.
2. Call `vector_search` to find candidate chunks for a question, or
   `find_entities` when the question asks which issues, pages or other
   entities match. Set `vector_search` `mode` to `local_semantic` for bounded
   graph expansion.
3. Call `fetch_evidence` on the chunk IDs you want to cite. It checks
   publication, permissions and any expected document or version again, so it
   also verifies a citation.
4. Call `get_document_context` when you need the ordered text around a chunk,
   or the document title.

The graph tools navigate between documents and entities; they never replace
source evidence. Call `describe_graph` first if you do not know the graph model
yet, or if selectors, relations or directions are unclear.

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

## `observe_graph` returns an empty observation

`vector_search` accepts `observe_graph: true`, but in this release it adds
nothing: the server's retrieval service runs no graph observer, because the
observer is wired only into a service without the semantic topology store, and
the server always has one. The graph fields under the response's `diagnostics`
stay empty, with no nodes, relations or documents, and the search results are
the same as without it.

To let the graph widen the results, set `mode` to `local_semantic`, which adds
passages found by a bounded graph expansion. To navigate the graph itself, use
the graph tools.

## Policy and audit status

`McpServer` records every call attempt and its outcome, validates each declared
JSON schema, and enforces argument, result-count and output-size budgets.
Every call passes these checks:

- **Tenant scope**: every tool except `describe_graph` requires `tenant_id`,
  which must match the caller's tenant, and `filters` cannot carry a
  `tenant_id` to reach another tenant.
- **Capability check**: all eleven tools declare `read`; nothing else is
  registered. The separate Explorer server calls the reader tools through
  this same pipeline.
- **Argument budget**: a ceiling on the size of the serialized arguments.
- **Schema validation**: the declared JSON schema, with
  `additionalProperties: false`.
- **Execution**: retrieval runs as the caller's principal, so source and
  document permissions apply.
- **Result budgets**: ceilings on the result count and the serialized output.
- **Audit**: an owner-only JSONL record of the principal, the tenant, a
  *digest* of the arguments, and the outcome. A call refused because the token
  does not hold its tenant is recorded too, from an MCP client or from the Tool
  Playground. Raw query text and bearer tokens are never written.

Network transports must use an authentication provider. The only exception is
local stdio, which opens no network listener and which the caller selects
explicitly.

## Call the tools from Python

An application or test can run the same server in process; see
[Use from Python](tool-configuration.md#use-from-python).

## Next

- [MCP quick start](setup-and-integration.md): start the server, connect
  Claude Desktop, Cursor or VS Code, issue reader keys, configure the tools.
- [Chat](../../chat/README.md): the HTTP chat API.
- [Troubleshooting](../../troubleshooting/README.md): when a client cannot
  connect.
