# Search with MCP and HarborRAG Explorer

Narrow a search to the evidence you need and use the Explorer to read the
results. For a first client connection, use the
[MCP quick start](setup-and-integration.md).

- [Filter search results](#filter-search-results)
- [Configure entity summaries and facets](#entity-summaries-and-facets)
- [Run the HarborRAG Explorer](#explorer-mcp-ui-server)

## Filter search results

`vector_search`, the runtime retrieval service (the SDK) and chat accept
filters that narrow the search to matching chunks.

### Filter evidence by Jira fields

Facets select whole entities and need the summary pipeline. Evidence chunks can
be filtered directly too: every chunk of a Jira issue document (its summary,
description and comments) carries the issue's typed custom fields under
`fields.<key>`. You can filter only on the fields that the source scope declares as
[facets](#facets-the-filterable-part-of-a-card) in `config/graph/build.yaml`. The next
ingestion run indexes them; a filter on any other field is refused.

- An attachment, such as a design document, is a document of its own and does not copy
  the fields. A `fields.*` filter is first resolved to the matching issues, then the
  search covers those issues' evidence *and* the evidence of every document attached to
  them. Editing a field in Jira therefore takes effect as soon as the issue is ingested
  again, without reprocessing its attachments.
- The key is the field's display name in snake case (`Story Points` ->
  `story_points`, `Budget ($)` -> `budget`). A name that collides with
  another or with a reserved runtime key, or is longer than 128 characters in
  snake case, falls back to the field ID (`fields.customfield_10042`). An issue
  keeps at most 128 fields, the first in key order; the rest are left out with
  a warning in the worker log.
- Free-text custom fields are left out; they are searchable as evidence
  instead.
- A cascading select, such as a country and its city, keeps both levels, so a filter on
  either one matches the issue.

Values keep their Jira type and match exactly, case included. One string, number or
`true`/`false` is an equality, a list of strings is "any of", and a mapping of bounds is a
numeric range:

```json
{
  "fields.component": "Billing",
  "fields.team": ["Platform", "Payments"],
  "fields.story_points": {"gte": 3}
}
```

A filter matching more than 10,000 issues is rejected with a request to narrow
it. A `fields.*` filter cannot be combined with other `should` alternatives.
Entity-lane enrichment then adds only evidence that matches the filter, so no
chunk of a non-matching issue is fused back in.

The field map and the attachment-to-issue link are written at ingestion, so
documents ingested earlier gain them when they are next reprocessed.

### Filter keys for `vector_search`

`vector_search` and the runtime retrieval service accept three families of keys
in `filters`: the indexed payload keys below, `fields.<key>` and
`facet.<name>`. Any other key is rejected with
`unsupported evidence filter key(s)`. A `facet.<name>` key reads the knowledge
graph, so in this release `vector_search` answers it with `forbidden: forbidden`
and the SDK raises `GraphSearchClosedError`.
`tenant_id` is never a filter key; the tenant is the call's optional
`tenant_id` argument, within your key's grants, or else your key's own tenant.

| Group | Keys |
| --- | --- |
| Document and chunk | `document_id`, `document_version_id`, `record_kind`, `chunk_kind`, `document_kind`, `language`, `relative_path` |
| Connector and source item | `connector_type`, `source_scope_id`, `source_item_id`, `parent_source_item_id`, `attachment_id`, `graph_source_node_key` |
| Connector container | `space_id`, `page_id`, `project_id`, `project_key`, `issue_key` |
| Source descriptor | `status`, `status_category`, `item_type`, `priority`, `assignee`, `reporter`, `labels`, `components`, `created_at`, `last_modified` |

The `project_id` key is a connector's own project, such as a Jira project, and
`source_scope_id` is the source scope that `list_sources` returns as
`source_id`. To search only some HarborRAG projects or sources, pass the
`labels` IDs of `list_sources` in `project_ids` and `source_ids` instead; see
[Narrow a search to projects and sources](README.md#narrow-a-search-to-projects-and-sources).

Matching rules:

- A string matches exactly.
- A list matches any of its members; its items must be unique strings.
- `created_at` and `last_modified` take exact ISO-8601 strings, not ranges.
- Every indexed key above holds text and takes strings only, so write a page ID as
  `"123456"`. A number, `true`, `false` or a range such as `{"gte": ...}` on one of them
  is rejected, and the error says to pass a string or a list of strings.
- A number, such as `5` or `3.5`, and the range bounds `gte`, `gt`, `lte` and `lt` match
  only `fields.<key>` and `facet.<name>` fields stored as numbers. A number of more than
  64 bits is rejected.

```json
{
  "source_scope_id": "jira-main",
  "status_category": ["To Do", "In Progress"],
  "last_modified": "2026-10-01T00:00:00Z"
}
```

Keys combine with AND. HarborRAG builds only equality, any-of and range conditions from
`filters`, so a filter cannot express "not equal" or "field exists". The list of indexed
keys is `EVIDENCE_PAYLOAD_INDEXES` in
`packages/harborrag-engine/src/harborrag_engine/ingestion/projections/vector/vector_store.py`.

## Entity summaries and facets

A **source entity** is one item of a source with everything attached to it,
such as a Jira issue with its comments and attachments. The summary worker can
write a card, a short dossier, for each source entity; `find_entities` and
`facet.*` filters search those cards. Both read the knowledge graph, which is
closed in this release: the MCP server does not serve `find_entities`, and
`vector_search` answers a `facet.*` filter with `forbidden: forbidden`. The
settings below still decide which cards the summary worker writes.

Background summaries need their own approval. To summarize every source scope
with a published document in the worker's tenant, set
`HARBORRAG_SUMMARY_PROCESSING_ALLOWED=true` in the worker's environment, beside
`HARBORRAG_TENANT_ID`, and change `HARBORRAG_SUMMARY_PROCESSING_REVISION`, `v1`
by default, whenever that approval changes. On the development stack all three go
in `env/.env.temporal`. The approval covers that one tenant only. The
summarization switch, model and budget of
[graph build](../../configuration/graph-build-config.md#summarization) must also
be configured. HarborRAG keys never authorize model calls. Without the approval,
a scope is summarized only while current permission snapshots allow processing.
A card written under the approval depends on no permission snapshot, so no caller
can read it until graph search reopens with its own access filter. The worker still
spends model calls on those cards.

Two settings decide what a card is and whether it can be searched:

- `HARBORRAG_SUMMARY_ENTITY_CARD_MAX_WORDS` (default `60`) is the length limit
  of a source-entity card. A source entity is the first level that spans
  documents, so it is the one worth writing as a dossier rather than a
  navigation hint. Raising the limit regenerates source-entity cards and
  leaves every other level cached, because the limit is part of the summary
  policy fingerprint.
- `HARBORRAG_SUMMARY_ENTITY_INDEX_ENABLED` (default `false`) publishes each
  accepted card as its own searchable vector point, so a question about a
  whole issue reaches the issue rather than one chunk of it. It needs a vector
  store reachable from the summary worker and costs one embedding per entity
  per regeneration. Set it to the same value for the worker
  (`env/.env.temporal`) and the MCP server (`env/.env.mcp`). No MCP tool of
  this release searches those points. Nothing is served from the point itself:
  a hit yields a node key, and the summary authority checks that binding's
  permissions and freshness again before releasing any evidence.

A card also reports its `coverage_mode`. `partial` means the connector found
source items, such as an attachment still in OCR or one nothing can parse, that
had no published version when the card was written; the card says how many.
Treat a `partial` dossier as provisional: it is replaced automatically once the
missing document lands.

### Facets: the filterable part of a card

A source scope can declare **facets**: named facts every entity card in that
scope carries. Each facet copies a structured field the connector already
extracted, verbatim and with no model call. Declare them per source in
`config/graph/build.yaml`, at most 12 per source. `field` takes a standard
issue attribute such as `status`, or a custom field by display name or
`customfield_NNNNN` ID; `type: integer` stores the value as a number so range
filters work:

```yaml
tenants:
  - tenant_id: DEFAULT
    sources:
      - source_scope_id: jira-main
        facets:
          - name: stage
            field: status
          - name: component
            field: "Component"
          - name: team
            field: "Team"
          - name: story_points
            field: "Story Points"
            type: integer
```

An entity whose issue does not set a declared field has no value for that
facet. Facets are part of the summary policy fingerprint, so editing them
regenerates that scope's source-entity cards and nothing else.

With `HARBORRAG_SUMMARY_ENTITY_INDEX_ENABLED=true`, facets are also written to
the entity point's payload under `facet.<name>` and indexed. A filter such as
`{"facet.stage": "Done"}` selects entities on the entity lane, which reads the
knowledge graph, so `vector_search` and the runtime retrieval service (the SDK)
refuse it in this release.

## Explorer MCP UI server

The **HarborRAG Explorer** is an
[MCP App](https://modelcontextprotocol.io/extensions/apps/overview): a tool whose
result is an interactive UI that the client renders in a sandboxed frame. It is
built with FastMCP 4 `FastMCPApp` and [Prefab](https://prefab.prefect.io/docs/welcome)
components, and it runs as its own MCP server, `harborrag-mcp-ui`.

The Explorer is optional. The reader server keeps its own tools and never
imports it, its image does not contain it, and `mcp.sh` never starts it. Add
the Explorer to a client as a second server when people want to search the
corpus themselves. Its dependencies, FastMCP Apps and Prefab, come from the
`ui` extra; without that extra `harborrag-mcp-ui` exits with an install hint.

| Tool | Visible to | Purpose |
| --- | --- | --- |
| `open_explorer` | Model | Opens the UI; `query` pre-runs an evidence search, `tenant_id` preselects the tenant the UI searches, and each search checks it against the key's grants |
| `explorer_search` | App only | Evidence search |
| `explorer_read` | App only | One evidence chunk with its reading window, or a window of a document |
| `explorer_browse` | App only | Pages of the sources the key's grants reach |

The Explorer's entity search, document list and graph view call the hidden
tools of the [reader catalog](README.md#hidden-graph-entity-and-document-listing-tools),
so it does not offer them in this release, and it serves no `explorer_graph`
tool. The UI has these tabs:

- **Search** runs `vector_search`. Select a hit to open its evidence in the
  Reader. **Ask the assistant about these results** sends the top hits, with
  evidence IDs, to the chat.
- **Reader** shows the full evidence, its section, and the surrounding chunks
  from `get_document_context`. **Send to chat** posts the evidence as a message
  that cites its evidence ID. **Add to conversation context** gives it to the
  model without starting a reply. **Continue reading** pages through the
  document.
- **Sources** pages through `list_sources`: the sources the key's grants
  reach.
- **Tools** lists the reader catalog.

Every Explorer tool calls the same handlers the reader server registers, for
the caller of the same HarborRAG key, with the same configuration file, access
check, budgets, output-schema checks and audit trail. A call that names no
tenant runs in the key's own tenant, and the owner token runs no search. A key
whose grants reach every tenant must name one, even to open the Explorer: as on
the reader server, a call that names none is refused with
`tenant_required: tenant_id is required`. A tab
exists only while its reader tool is enabled, and the server refuses to start
when none is.

### Run the Explorer

Run it like the reader server: it accepts the same flags and environment, and
the same HarborRAG keys, in `HARBORRAG_MCP_API_KEY` on stdio and as the bearer
token over HTTP. Over HTTP it listens on port `8011`
by default, set by `HARBORRAG_MCP_UI_PORT`, and serves only `/healthz` besides
the MCP endpoint. The status page and configuration API stay on the reader
server.

From a checkout, `scripts/deployment/mcp-ui.sh` runs it in Docker the way
`mcp.sh` runs the reader server:

| Command | Behavior |
| --- | --- |
| `mcp-ui.sh [OPTION...]` | Stdio server for an MCP client; options go to `harborrag-mcp-ui` |
| `mcp-ui.sh --check` | One-off handshake that prints the Explorer tools |
| `mcp-ui.sh --http` | Starts the HTTP server in the background and waits for its health check |
| `mcp-ui.sh down` / `mcp-ui.sh logs` | Stops, or shows the logs of, the background HTTP server |
| `mcp-ui.sh --build ...` | Rebuilds the reader image and the Explorer layer first |

The container comes from `deploy/compose/docker-compose.mcp-ui.yml`. It extends
the reader service, so it gets the same env files, Docker network, read-only
database role and object-store user, and read-only `config/` mount. Its image,
`deploy/docker/Dockerfile.mcp-ui`, is a thin layer over the reader image that
adds only the locked `ui` extra. Its audit trail lives in its own
`harborrag-mcp-ui-audit` volume.

To run it without Docker from a checkout, start the stack and run
`scripts/deployment/dev.sh mcp-access` first. `--local-stack-root` then takes
only the database name, the published ports and the read-only accounts'
passwords from `env/.env.database`, including the `harborrag_search` login it
reads permissions with. It never takes the Postgres owner or RustFS root
credentials, `HARBORRAG_SECRETS_ENCRYPTION_KEY`, or the
`HARBORRAG_CONTROL_DB_URL` line, which holds the host CLI's owner URL. An
`--http` run also ignores a `HARBORRAG_MCP_API_KEY` written in any env file.
From the repository root:

```bash
uv sync --all-packages --extra production --extra ui
uv run harborrag-mcp-ui --check --local-stack-root .
uv run harborrag-mcp-ui --http --local-stack-root .
```

On a server where the package is installed:

```bash
pip install 'harborrag-mcp-server[reader,ui]'
harborrag-mcp-ui --http --env-file /etc/harborrag/reader.env --config /etc/harborrag/mcp.yaml
```

For a stdio client that renders MCP Apps, register both servers, each with
your HarborRAG key:

```json
{
  "mcpServers": {
    "harborrag": {
      "command": "harborrag-mcp",
      "args": ["--env-file", "/etc/harborrag/reader.env"],
      "env": {"HARBORRAG_MCP_API_KEY": "<your-harborrag-key>"}
    },
    "harborrag-explorer": {
      "command": "harborrag-mcp-ui",
      "args": ["--env-file", "/etc/harborrag/reader.env"],
      "env": {"HARBORRAG_MCP_API_KEY": "<your-harborrag-key>"}
    }
  }
}
```

Clients without MCP Apps support get a short text result from
`open_explorer`. The renderer script loads from `cdn.jsdelivr.net`, which the
tool declares in its resource CSP, so the client must allow that origin.

### Inspect with the MCP Inspector

The [MCP Inspector web client](https://modelcontextprotocol.io/docs/2026-07-28/tools/inspector/web)
shows every tool, the JSON-RPC traffic, and an **Apps** tab that renders the
Explorer. Start the Explorer over HTTP, then launch the Inspector against it:

```bash
scripts/deployment/mcp-ui.sh --http
npx @modelcontextprotocol/inspector --server-url http://127.0.0.1:8011/mcp
```

Open the URL the Inspector prints, because it carries the Inspector's
per-launch session token. In the server's **Server Settings**, add the header
`Authorization: Bearer <your-harborrag-key>` and connect. Then open
**Apps** and select `open_explorer`. Point the Inspector at port `8010` to
inspect the reader tools instead.

The Apps sandbox is served over plain `http`. Browse the Inspector at
`localhost` or `127.0.0.1`, not at `[::1]`, or the frame is blocked.
