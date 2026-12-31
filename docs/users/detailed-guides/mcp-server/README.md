# MCP Tools

Look up the tools HarborRAG offers to AI assistants, IDEs and agents, what
each one takes and returns, and the order to call them in. The
[Model Context Protocol](https://modelcontextprotocol.io/) (MCP) is an open
standard that lets such a client discover and call tools on a server. The
HarborRAG MCP server, `harborrag-mcp` from the `harborrag-mcp-server` package,
exposes five read-only tools that search and read your indexed content. Every
call runs for the HarborRAG key the client presents, reads only what that key's
grants cover, passes the same policy checks and is written to an audit log.

Start with the [MCP quick start](setup-and-integration.md), or go straight to
[client setup](clients.md), [server operations](server-operations.md), or
[search and HarborRAG Explorer](search-and-explorer.md).

## Tools

A few terms used below:

- A **tenant** is an isolated workspace. Every tool except `whoami` reads one
  tenant: the one its optional `tenant_id` names, or else the key's own tenant.
  A key whose grants reach every tenant must name one. A `tenant_id` is 1 to
  128 ASCII letters, digits, `.`, `_` or `-`, starting with a letter or digit.
  The server reads it as sent, so one with a space around it is refused.
- A **chunk** is one indexed passage of a document; its `chunk_id` is what
  you pass to `fetch_evidence` to read and cite it.
- **Evidence** is source text you may cite.

The ranges below are the effective values of the shipped
`config/mcp/server.yaml`; a deployment can lower them per tool or per tenant.
Every tool except `whoami` also takes the optional `tenant_id` described above.

| Tool | Required arguments | Optional arguments | Returns |
| --- | --- | --- | --- |
| `vector_search` | `query` | `project_ids` and `source_ids` (1–20 IDs each, [below](#narrow-a-search-to-projects-and-sources)), `top_k` (1–20, default 5), `lane` (`dense`/`sparse`/`hybrid`, default `hybrid`), `filters`, `include_content` (default true), `score_threshold` (0.0–1.0), `mode` (`flat` only); a `facet.*` filter is refused ([below](#graph-options-are-refused)) | Matching chunks the key may read, retrieval diagnostics and cost availability |
| `fetch_evidence` | `items[].chunk_id` (1–10 items) | Expected document and version IDs per item | Canonical text, a citation locator, and `available`/`unavailable`/`output_limit` per item; a chunk outside the key's grants is `unavailable`, like an unknown one |
| `get_document_context` | `document_id` | Expected version, one anchor (chunk or section path), `cursor`, `limit` (1–10), `include_outline` | `document_title`, ordered evidence chunks, and a cursor bound to the tenant, principal and version |
| `list_sources` | None | Source-scope IDs (`source_ids`), connector types, `cursor`, `limit` (1–20) | The sources the key's grants reach that hold labelled published documents, with connector and freshness metadata and their `labels` |
| `whoami` | None | None | The key's caller, the same body `GET /v1/me` returns: `principal_id`, `caller_kind`, `user_id`, `key_id`, `tenant_id`, `group_ids`, `grants`, `role` and `legacy_owner`, the old owner of a key moved from an earlier release or else `null`. IDs only, never names or emails |

What the catalog leaves out:

- Chat is **not** an MCP tool. It is the HarborRAG HTTP API at
  `/v1/chat/completions`; see [Chat](../../chat/README.md).
- Ingestion is controlled through the CLI or the authenticated HTTP API, never
  through MCP.
- A separate server, `harborrag-mcp-ui`, offers the interactive
  [Explorer](search-and-explorer.md#explorer-mcp-ui-server): a UI that helps
  people search and read the corpus, rather than an evidence source for
  models.

The server also sends clients that show server-level `instructions` a short
guide to which tool fits which question.

### Hidden graph, entity and document-listing tools

Seven tools of earlier releases cannot yet limit what they read to a key's
grants: `describe_graph`, `graph_triplet_search`, `graph_subgraph_search`,
`graph_path_search`, `resolve_graph_nodes`, `find_entities` and
`list_documents`. The server neither lists nor runs them. A call to one answers
exactly like a call to a tool that does not exist, for example
`Unknown tool: 'find_entities'`. A configuration file may still name them; see
[Tool configuration](tool-configuration.md#per-tool-controls).

### Narrow a search to projects and sources

Each source that `list_sources` returns carries `labels`, the IDs of the tenant,
project and source its documents belong to:

```json
{
  "source_id": "jira-main",
  "name": "Jira DEMO",
  "connector_type": "jira",
  "labels": {"tenant_id": "engineering", "project_id": "prj-demo", "source_id": "src-demo-jira"}
}
```

The excerpt leaves out the other fields, and its values are examples. To search
only some projects or sources, pass `labels.project_id` values in
`vector_search`'s `project_ids` and `labels.source_id` values in its
`source_ids`:

- Each list takes 1 to 20 unique IDs of up to 128 ASCII letters, digits, `.`,
  `_`, `:` or `-`, starting with a letter or digit. Leave a list out to search
  everything the key may read; an empty list is refused.
- The search covers every named project and source together. A project the
  key's grants cover only in part gives the sources of it the key may read.
- A project or source outside the grants answers `not_found: not found`, the
  same as one that does not exist.
- A malformed list is refused before any search, with a message such as
  `project_ids must be a list of 1 to 20 unique IDs, each 1 to 128 ASCII letters, digits, '.', '_', ':' or '-', starting with a letter or digit`.

Two similar names hold other IDs. `filters.project_id` is a connector's own
project field, such as a Jira project. The `source_id` that `list_sources`
returns is the source-scope ID, which the `source_scope_id` filter and the
`source_ids` argument of `list_sources` itself take.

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
| `project_id` | HarborRAG source scope ID, which can differ from a provider's project ID and from the `labels.project_id` that [narrows a search](#narrow-a-search-to-projects-and-sources) |
| `url`, `page`, `section_path` | HTTP(S) source link, first page and ordered headings |
| `parent_document_id` | Attachment parent ID when your key's grants cover the parent; otherwise it and the attachment's `url` are `null`. A retired parent's ID can remain visible while its content is unavailable. |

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
| `not_enabled` | The deployment has not turned this feature on. | Use another tool, or ask the operator. |
| `no_indexed_content` | Nothing has been ingested for this tenant yet. | Ingest a source, then search again. |
| `not_configured` | The server has no backend for this tool. | Ask the operator; retrying does not help. |
| `backend_unavailable` | A store or model the tool needs failed or timed out. | Retry later; the operator sees the cause in the server logs. |

The message never contains stored content, store names or provider details. A
call refused before the tool runs because an argument breaks the tool's schema
carries no code; its message says what to fix. Of the codes above, only
`not_configured` and `backend_unavailable` count toward the server's error
rate. A call that fails without a code counts too: an `unavailable:`
permission outage from the [access refusals](#access-refusals) below, or an
unexpected server error. A refusal the caller can fix, such as a schema
refusal or any other access refusal, does not count.

### Access refusals

The access check runs before the tool. Its refusal reaches an MCP client as an
error result whose text is the outcome and a fixed message, and never says more,
so a tenant, project, source or document outside your grants reads exactly like
one that does not exist:

| Text | Meaning | What to do |
| --- | --- | --- |
| `unauthenticated: invalid API key` | The call has no HarborRAG key, or its key is malformed, unknown, wrong, revoked or expired. The owner token gets this answer too, because it reads no data. | Present a valid key. |
| `not_found: not found` | The tenant, project or source the call names lies outside the key's grants, or does not exist. | Name one your grants reach, or leave the argument out. |
| `forbidden: forbidden` | The key's role is too low for the tool, or a `vector_search` filter on a `facet.*` field asks for the knowledge graph, which is closed in this release. | Drop the `facet.*` filter, or ask an admin for a higher role. |
| `unavailable: permissions could not be read; retry later` | The server could not read the permission store. | Retry later; the operator sees the cause in the server logs. |
| `tenant_required: tenant_id is required` | The key's grants reach every tenant, and the call names none. | Pass `tenant_id`. |

`whoami` shows the tenant, groups and grants the server sees for your key. Each
server process keeps a key's permissions for at most 60 seconds, so a revoked
key or a changed grant takes effect within that time.

## Defaults and limits

Each deployment sets tool defaults and limits in
[`config/mcp/server.yaml`](../../../../config/mcp/server.yaml); see
[Tool configuration](tool-configuration.md#tool-configuration). The shipped
file sets `vector_search` `top_k` to 5. To see the values this file gives a
tenant, read `GET /api/tools?tenant_id=<tenant>` on the server's HTTP transport.
A tenant's `retrieval.top_k` runtime setting replaces the `top_k` default and is
not shown there.

- For compact discovery, call `vector_search` with `include_content: false`,
  then fetch the chunks you choose with `fetch_evidence`.
- `vector_search` reports `cost.status: unavailable` until embedding and
  reranking cost telemetry is available; an unknown charge is never reported
  as zero. Document, evidence and source reads claim no model charges.
- Every metadata and content read checks publication and permissions again
  after reading.
- Cursors are scoped to the tenant and principal and live in process memory,
  so a server restart invalidates them. They expire after 24 hours.

Every tool call needs a HarborRAG key: the bearer token over HTTP, or
`HARBORRAG_MCP_API_KEY` for a stdio server; see
[Connect an MCP client](clients.md). Changing the server's configuration needs
the owner token, which reads no data; see
[Give MCP clients a HarborRAG key](server-operations.md#tenant-bound-reader-keys-and-shared-corpus-access).
Each credential may also send at most 10 requests per second and run 4 at once,
by default; a request over a limit is refused before any tool runs. See
[Request limits](server-operations.md#request-limits).

## Evidence workflow

1. Call `whoami` when you do not know which tenant your key reads and which
   grants it holds.
2. Call `list_sources` to see the sources those grants reach, and the
   `labels` IDs that [narrow a search](#narrow-a-search-to-projects-and-sources).
3. Call `vector_search` to find candidate chunks for a question, with
   `project_ids` or `source_ids` when only some projects or sources matter.
4. Call `fetch_evidence` on the chunk IDs you want to cite. It checks
   publication, permissions and any expected document or version again, so it
   also verifies a citation.
5. Call `get_document_context` when you need the ordered text around a chunk,
   or the document title.

<a name="observe_graph-returns-an-empty-observation" id="observe_graph-returns-an-empty-observation"></a>

## Graph options are refused

The knowledge graph is closed in this release, so `vector_search` searches
passages only:

- `mode` accepts only `flat`, and `observe_graph` is no longer an argument. A
  call with another `mode`, or with `observe_graph` at all, even `false`, fails
  the tool's schema with a message that starts
  `MCP arguments do not match the tool schema.`
- A filter on a `facet.*` field answers `forbidden: forbidden` before any
  search runs.

Leave them out: the other filters and arguments search the passages your key
may read.

## Policy and audit status

`McpServer` records every call attempt and its outcome, validates each declared
JSON schema, and enforces argument, result-count and output-size budgets. A
call to a tool the server does not have, a hidden one included, is refused
first as an unknown tool.

What a caller sees of a tool the configuration disables depends on how it was
disabled. The Tool Playground follows the configuration at once, while the
tools an MCP client lists are fixed when the server starts:

| The tool is disabled | An MCP client | The Tool Playground |
| --- | --- | --- |
| For every tenant, before the server started | Does not list it. A call answers `Unknown tool: '<tool>'` | Does not list it. A call answers `403` with `MCP tool <tool> is disabled` |
| For every tenant, while the server runs | Lists it until the server restarts. A call answers `MCP tool <tool> is disabled` | The same as above |
| For the caller's tenant | Lists it. A call answers `MCP tool <tool> is disabled` | The same as above |

Apart from a call to an unknown tool, every call passes these steps in order:

1. **Caller**: the call's caller comes from its HarborRAG key, never from the
   arguments. A call without a usable key is refused as `unauthenticated`.
2. **Access check**: a `tenant_id` that is not a tenant ID, such as `*` or one
   with a space inside or around it, is refused, and so is a malformed
   `project_ids` or `source_ids`.
   Then the key's grants decide the tenant, which replaces the `tenant_id`
   argument, and the projects and sources the call may read, narrowed to the
   ones it names.
3. **Capability check**: a tool the configuration disables is refused, and
   every tool declares `read`; nothing else is registered. The separate
   Explorer server calls the reader tools through this same pipeline.
4. **Argument budget**: a ceiling on the size of the serialized arguments.
5. **Schema validation**: the declared JSON schema, with
   `additionalProperties: false`. `filters` cannot carry a `tenant_id` to reach
   another tenant.
6. **Execution**: the tool reads only what the access check allowed.
7. **Result budgets**: ceilings on the result count and the serialized output.
8. **Audit**: an owner-only JSONL record of the principal, the tenant, a *digest*
   of the arguments, and the outcome. A call refused before the tool runs is
   recorded too, from an MCP client or from the Tool Playground. Raw query text and
   keys are never written.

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
