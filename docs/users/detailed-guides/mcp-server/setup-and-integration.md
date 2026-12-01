# MCP Setup and Integration

Start the HarborRAG MCP server and connect an AI assistant or IDE to it, such
as Claude Desktop, Cursor or VS Code. The assistant can then search and cite
your indexed content through HarborRAG's tools. This page also covers reader
keys for other people, the local status page, tool configuration and the
container image. What each tool does is in [MCP Tools](README.md).

An **MCP client** is the application that calls the tools; a **transport** is
how it reaches the server: as a child process over standard input and output
(stdio), or over HTTP.

## Choose a transport

| Transport | Command | Authentication | Use when |
| --- | --- | --- | --- |
| [stdio](#stdio-for-external-clients) | `harborrag-mcp` (checkout: `scripts/deployment/mcp.sh`) | None; no network listener | An MCP client (IDE, assistant, agent) starts the server itself |
| [Local HTTP](#local-http-and-status-ui) | `harborrag-mcp --http` (checkout: `scripts/deployment/mcp.sh --http`) | Bearer token, loopback only | You want the status page, the Tool Playground, or an HTTP-capable client |
| [In-process Python](#use-from-python) | `McpServer(...)` | The caller's own runtime | An application or test needs direct control |
| [Container](#container-image) | `docker run harborrag-mcp` | None; stdio only | A client starts the server from an image |

If this is your first time, use stdio from a repository checkout and follow
[Connect an MCP client](#connect-an-mcp-client).

All transports expose the same eleven read-only tools and pass through the same
policy and audit checks. Over HTTP, tool calls accept `reader` and `owner`
tokens that hold the tenant; changing the server's configuration needs the
`owner` token. Chat is **not** in the MCP catalog; it is the HarborRAG HTTP API
at `/v1/chat/completions`.

## Before you start

1. Set up a checkout with some ingested content by following the
   [Quick Start](../../../getting-started/quick-start.md). The MCP server reads
   the databases and the object store, so those data services must be running;
   `scripts/deployment/dev.sh data` starts only them.
2. Create the environment files once, if the Quick Start has not already:

   ```bash
   scripts/deployment/dev.sh bootstrap
   ```

   This creates the git-ignored `env/` files with mode `0600` and writes a
   random local bearer token, the **owner token**, to
   `HARBORRAG_MCP_BEARER_TOKEN` in `env/.env.mcp`. The MCP wrapper reads
   `env/.env.database` and `env/.env.mcp`, `env/.env.models` when it exists,
   and only `HARBORRAG_ENV` from `env/.env.api`. The server never connects with
   the Postgres owner or the MinIO root account of `env/.env.database`; it has
   read-only accounts of its own, whose random passwords bootstrap writes there
   as `POSTGRES_MCP_PASSWORD` and `MINIO_MCP_PASSWORD`.
3. Give those read-only accounts their passwords once `scripts/deployment/dev.sh up`
   has started the stack, whose API applies the database migrations:

   ```bash
   scripts/deployment/dev.sh mcp-access
   ```

   The migrations create the `harborrag_mcp` Postgres role and its table
   grants. `mcp-access` sets the role's password and creates or refreshes the
   `harborrag-mcp` MinIO user. The details are in
   [Read-only database and object-store accounts](#read-only-database-and-object-store-accounts).
4. Decide what the server may read. The shipped `env/.env.mcp` sets these two
   lines, so every principal in the `DEFAULT` tenant, where your checkout's
   connections are imported, reads its whole published corpus, as `chat` does:

   ```bash
   HARBORRAG_CORPUS_ACCESS_MODE=tenant_shared
   HARBORRAG_CORPUS_SHARED_TENANT_ID=DEFAULT
   ```

   Remove both lines to return to the code default,
   `HARBORRAG_CORPUS_ACCESS_MODE=source_acl`, where a caller sees only the
   documents whose source permissions it holds. A running server keeps its old
   policy until you restart it. An `env/.env.mcp` created from an older
   template has no such lines, and every tool then answers with empty results;
   add them to get the same. The details are in
   [Shared corpus access](#shared-corpus-access).

The MCP server never needs `HARBORRAG_SECRETS_ENCRYPTION_KEY`: it never
decrypts stored connector secrets and is not given the key.

## stdio for external clients

With stdio, the MCP client starts the server as a child process and talks to it
over standard input and output; no port is opened. An installed package
provides the `harborrag-mcp` command, which reads `HARBORRAG_*` settings from
the process environment or from one or more `--env-file` options. In a
checkout, use the wrapper `scripts/deployment/mcp.sh`, which runs the server in
Docker with the checkout's `env/` files.

Check that the server starts and lists its tools, without opening any provider
connection:

```bash
scripts/deployment/mcp.sh --check
```

The first run builds the image, which takes a few minutes. The check runs the
image with no network, so the data services need not be running. It performs
the MCP initialization handshake in memory and prints the tool names:

```text
["vector_search", "fetch_evidence", "get_document_context", "list_sources", "describe_graph", "graph_triplet_search", "graph_subgraph_search", "graph_path_search", "resolve_graph_nodes", "list_documents", "find_entities"]
```

Do not run `scripts/deployment/mcp.sh` without `--check` in a terminal. An MCP
client must start it with stdin and stdout connected to pipes; started from a
terminal, it exits with that guidance instead of waiting for a client that
never comes.

### Run the wrapper and forward server options

The wrapper runs the server in the `harborrag-mcp` container from
`deploy/compose/docker-compose.mcp.yml` and builds the image the first time.
The container joins the Docker network of the data services, so start those
first. Only `--check` runs without them.

| Command | Behavior |
| --- | --- |
| `mcp.sh [OPTION...]` | Stdio server (`docker compose run -T`); options are forwarded to `harborrag-mcp` |
| `mcp.sh --check [OPTION...]` | One-off handshake that prints the advertised tools |
| `mcp.sh --http` | Checks the configuration, then starts the HTTP server in the background and waits for its health check |
| `mcp.sh down` / `mcp.sh logs` | Stops, or shows the logs of, the background HTTP server |
| `mcp.sh --build ...` | Rebuilds the image first; use it after source or dependency changes |

Forwarded options are the `harborrag-mcp` flags (`--config`, `--transport`,
`--env-file`, ...). Paths refer to the container, where the checkout's
`config/` is mounted read-only at `/app/config`. The HTTP port and path come
from `env/.env.mcp`.

On a server where the package is installed instead of a checkout, run the
command directly, without the wrapper or checkout-specific variables:

```bash
harborrag-mcp --http --env-file /etc/harborrag/reader.env --config /etc/harborrag/mcp.yaml
```

### Override launcher settings with environment variables

| Variable | Redirects |
| --- | --- |
| `DATABASE_ENV_FILE` | `env/.env.database` |
| `MODEL_ENV_FILE` | `env/.env.models` |
| `MCP_ENV_FILE` | `env/.env.mcp` |
| `API_ENV_FILE` | `env/.env.api`, read only for `HARBORRAG_ENV` |
| `HARBORRAG_MCP_IMAGE` | The image tag (default `harborrag-mcp-mcp`) |
| `HARBORRAG_MCP_STARTUP_TIMEOUT` | Seconds `--http` waits for the health check (default `120`) |

The database file supplies the Compose variables that build the backend
addresses and the server's read-only credentials; the MCP file is required and
the model file is optional. Compose reads the files as data, so no shell code
in an env file runs. A model variable that no file sets is named before the
server starts; see
[Checks before the HTTP server starts](#checks-before-the-http-server-starts).

## Connect an MCP client

Register the checkout's wrapper as a stdio server in your client. Replace
`/path/to/HarborRAG` with the absolute path of your checkout. The client then
starts the server itself whenever it needs the tools; the data services must
already be running. The wrapper is a Bash script that calls Docker, so the
client must be able to run both.

Each block below holds only the HarborRAG values; where the file lives and how
to reload it are in the client's own MCP documentation, linked in each block.

<details markdown="1">
<summary>Claude Desktop</summary>

Add the server to `claude_desktop_config.json`, then restart Claude Desktop.
See [Connect to local MCP servers](https://modelcontextprotocol.io/docs/develop/connect-local-servers)
for where the file is and how to read the logs.

```json
{
  "mcpServers": {
    "harborrag": {
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh"
    }
  }
}
```

</details>

<details markdown="1">
<summary>Cursor</summary>

Add the server to `.cursor/mcp.json` in a project, or to `~/.cursor/mcp.json`
for every project. See [Cursor MCP documentation](https://cursor.com/docs/mcp).

```json
{
  "mcpServers": {
    "harborrag": {
      "type": "stdio",
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh"
    }
  }
}
```

</details>

<details markdown="1">
<summary>VS Code</summary>

Add the server to `.vscode/mcp.json` in your workspace. VS Code's format uses
`servers` instead of `mcpServers`. See the
[VS Code MCP configuration reference](https://code.visualstudio.com/docs/agents/reference/mcp-configuration).

```json
{
  "servers": {
    "harborrag": {
      "type": "stdio",
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh"
    }
  }
}
```

</details>

<details markdown="1">
<summary>Other clients</summary>

Any client that starts stdio servers takes the same command,
`/path/to/HarborRAG/scripts/deployment/mcp.sh`, with no arguments. A client
that connects over HTTP instead uses `http://127.0.0.1:8010/mcp` with an
`Authorization: Bearer <token>` header; start that server and find the token in
[Local HTTP and status UI](#local-http-and-status-ui). Where to enter either
value is in your client's MCP documentation.

</details>

When it worked, the client lists HarborRAG's eleven tools, the same names that
`mcp.sh --check` printed. Every tool except `describe_graph` needs a tenant, so
tell the assistant to use tenant `DEFAULT`, or the tenant your content is in.
If the client shows no tools, run `scripts/deployment/mcp.sh --check` in a
terminal to see whether the server itself starts.

## Local HTTP and status UI

Start the HTTP transport in the background. It answers on `127.0.0.1` only:

```bash
scripts/deployment/mcp.sh --http
```

When the server is healthy, the wrapper prints
`HarborRAG MCP status UI: http://127.0.0.1:8010/` and how to stop it
(`scripts/deployment/mcp.sh down`).

The container joins `harborrag-data-network` and reaches Postgres, the object
store, Qdrant and the graph store by their service names there. It signs in to
Postgres as the read-only `harborrag_mcp` role and to MinIO as the
`harborrag-mcp` user. Those addresses are fixed in
`deploy/compose/docker-compose.mcp.yml` and use no TLS, which the server
accepts only when `HARBORRAG_ENV=dev`. Docker publishes the server on
`127.0.0.1`, on the port `HARBORRAG_MCP_PORT` names.

### Checks before the HTTP server starts

The wrapper first checks that `harborrag-data-network` exists, in stdio mode
too. Without it, it says to run `scripts/deployment/dev.sh data` and exits with
status `2`. `--check` skips this check, because it runs with no network.

Then it runs `harborrag-mcp --http --preflight` once in the foreground. The
preflight loads the settings and connects Postgres, the object store, Qdrant
and the graph store the way the server does at start-up. In `api_key` mode it
also reads the reader-key table. Then it stops. When a step fails, nothing is
started and the wrapper exits with status `2`. The cause is one line:

```text
HarborRAG MCP preflight failed: ValueError: environment variable HARBORRAG_EMBED_API_KEY is not set
HarborRAG MCP HTTP server was not started. The line above says why: a missing setting belongs in env/.env.mcp or env/.env.models, an unreachable backend means the data services are not up yet ('scripts/deployment/dev.sh data'), and a refused login means the server's read-only accounts are missing ('scripts/deployment/dev.sh mcp-access').
```

When Postgres refuses the read-only role, the preflight line names the cause,
for example:

```text
HarborRAG MCP preflight failed: HarborUnavailableError: settings store is unreachable (cause: InvalidPasswordError)
```

`InvalidPasswordError` (a wrong or missing password) and
`InvalidAuthorizationSpecificationError` (a role that may not log in yet) both
mean the same step: run `scripts/deployment/dev.sh mcp-access`, then start the
server again. Compose stops earlier, with
`run scripts/deployment/dev.sh mcp-access to set POSTGRES_MCP_PASSWORD`, when
`env/.env.database` has no such value.

When the role can read a table the server does not need, the preflight refuses
to start and names those tables after the fix, for example on a database that
the API of this release has not migrated yet:

```text
HarborRAG MCP preflight failed: HarborConfigurationError: Postgres login harborrag_mcp can read 19 tables outside the MCP allow-list; apply the control-plane migrations, which set its grants, or revoke its SELECT on: document_failures, ingestion_tasks, ...
```

Start the API of the same release, for example with
`scripts/deployment/dev.sh api --build`, so that it applies the migrations, then
start the server again. The server makes the same check every time it starts,
not only in the preflight.

The wrapper also prints a `Note:` line in these cases, in stdio mode too. A
setting that has a default is never reported; left out of `env/.env.mcp`, it
uses that default.

| Note | What to do |
| --- | --- |
| `config/models/models.yaml reads ..., which env/.env.models does not set` | Copy the variables it names from `env-example/.env.models.example` and fill them in |
| `image ... was built from ... and the source has changed since` | Run the command again with `--build` |
| `image ... does not record a commit of this checkout` | The image was built before this check existed; run with `--build` once |

An image built from uncommitted changes cannot be compared, so the wrapper
says nothing about it.

If the server starts but is not healthy within `HARBORRAG_MCP_STARTUP_TIMEOUT`
seconds, the wrapper prints its last 20 log lines, stops it and exits with
status `2`. A running server comes back by itself after Docker or the host restarts.

Where the package is installed without a checkout, run the same check yourself
before starting the service:

```bash
harborrag-mcp --http --preflight
```

### Local HTTP endpoints

| Endpoint | Authentication | Purpose |
| --- | --- | --- |
| `http://127.0.0.1:8010/` | **None** | Status page, Tool Playground, configuration editor |
| `http://127.0.0.1:8010/healthz` | **None** | Health check: `status`, `service`, `transport`, `mcp_path`, `authentication` and `tool_count` |
| `http://127.0.0.1:8010/mcp` | Bearer token, scope `mcp:read` | The MCP transport itself |

The first two are deliberately open so a loopback health check needs no
credential. The page never shows the token, and every tool call and
configuration change behind it needs one.

The server answers only requests addressed to `127.0.0.1`, `localhost` or
`::1`. A request with another `Host` header gets `421 Misdirected Request`, and
one with an `Origin` header from another site gets `403 Forbidden Origin`.
To serve another name, such as a reverse proxy's, list it in
`HARBORRAG_MCP_ALLOWED_HOSTS`, separated by commas. A name that is not
loopback is accepted only with reader keys (`HARBORRAG_MCP_AUTH_MODE=api_key`).

### Request limits

Each credential, the owner token or a reader key, may send at most
`HARBORRAG_MCP_RATE_LIMIT` requests per second (default `10`, also the burst)
and have at most `HARBORRAG_MCP_MAX_INFLIGHT` running at once (default `4`).
Both limits count `/mcp` and `/api/tools` together. A request over a limit is
refused at once: `/mcp` answers with JSON-RPC error `-32000`, and `/api/tools`
with `429` and a `Retry-After` header. stdio, `/healthz` and the status page
are not limited, and each server process, such as the Explorer server, keeps
its own budgets.

To raise a limit, set its variable in `env/.env.mcp` and restart the server;
`0` turns that limit off, and any value that is not `0` or a positive integer
stops the launcher.

### Connect an HTTP client

Give the client the MCP URL and, as its bearer token, the value of
`HARBORRAG_MCP_BEARER_TOKEN` from `env/.env.mcp`. For example, with the
FastMCP Python client:

```python
from fastmcp import Client

client = Client("http://127.0.0.1:8010/mcp", auth="<token>")
```

### Run tools from the browser

The Tool Playground on the status page runs any tool by hand. Each step
unlocks the next:

1. Open `http://127.0.0.1:8010/`.
2. Under **Connect**, enter the owner token from `env/.env.mcp`, or a reader
   key issued by `harborrag auth keys create` (server in `api_key` mode), and
   select **Connect**. In `api_key` mode the owner token is accepted only when
   `HARBORRAG_MCP_READER_TENANT_ID` names one tenant.
3. Under **Choose a tenant**, pick one. A token bound to one tenant gets only
   that tenant: `HARBORRAG_MCP_READER_TENANT_ID` for the owner token, or the
   key's own tenant for a reader key. An unbound owner token gets every tenant
   that holds content, and **Other tenant...** to type another. A single tenant
   is chosen for you.
4. Pick a tool from the list. Its required arguments are shown, and the others
   are under **More options**.
5. Fill in the arguments and select **Run tool**. The tenant from step 3 is
   sent as `tenant_id`, so the form does not ask for it. The result appears in
   the panel on the right.

For an unbound owner token, the list holds every tenant that has a source
scope in the database. It also holds the tenants from the server settings:
`HARBORRAG_TENANT_ID` (`DEFAULT` when unset),
`HARBORRAG_CORPUS_SHARED_TENANT_ID` and the tenants that
`config/mcp/server.yaml` overrides. If the database does not answer within two
seconds, the list holds the settings tenants only and the server logs a
warning.

The page loads that tenant's effective catalog and builds argument controls
from each tool's JSON schema. A tool run goes through the same configuration,
policy, access and audit checks as the MCP transport. Results are shown as
formatted text, never injected as HTML, and retrieved content appears only
after an authenticated caller runs a tool.

### Configure tools from the browser

1. Open `http://127.0.0.1:8010/`.
2. Under **Connect**, enter the owner token, the value of
   `HARBORRAG_MCP_BEARER_TOKEN`, and select **Connect**.
3. Select **Configuration** at the top of the page. The editor loads the
   current settings, and **Load** reads them again.

The editor shows the validated JSON form of `config/mcp/server.yaml`. **Save**
writes it back as YAML in one atomic step; **Reload YAML** discards unsaved
changes and reloads the file. What the file controls is in
[Tool configuration](#tool-configuration).

The wrapper mounts `config/` read-only in the container. There the page
disables **Save** and says so, and `PUT /api/config` answers `409`. Edit
`config/mcp/server.yaml` in the checkout and select **Reload YAML**. **Save**
works where the server can write its configuration file, such as
`harborrag-mcp --http` from an installed package.

## Tenant-bound reader keys and shared corpus access

For anything beyond one developer's loopback session, do not share the owner
token. Give each person or workload its own **reader key**: a secret
bound to one tenant, with an expiry, that can list and run tools but cannot
change the server.

### Issue, list and revoke reader keys

1. Set `HARBORRAG_MCP_AUTH_MODE=api_key` in `env/.env.mcp` and restart the
   server.
2. Inside your repository checkout, create a key. `auth keys create` requires
   `--tenant`, `--owner` (`user-<name>`, `svc-<name>` or `team-<name>`),
   `--name` (the device or workload) and `--expires-in`. `--tenant` names the
   tenant the key may read and never defaults, so a mistyped tenant cannot mint
   a key in the wrong one:

   ```bash
   uv run harborrag auth keys create \
     --tenant engineering --owner user-alex --name alex-laptop --expires-in 7d
   ```

   The secret is written to `~/.harborrag/keys/alex-laptop.key`; the directory
   is created with mode `0700` when it is missing. `--secret-output` picks
   another new file, and `--migrate` applies pending control-plane migrations
   on a stack whose API has not started yet.

List a tenant's keys, revoke one key by its ID, or revoke every active key of
one owner in a tenant:

```bash
uv run harborrag auth keys list --tenant engineering
uv run harborrag auth keys revoke --key-id 0123456789abcdef01234567 --reason "laptop lost"
uv run harborrag auth keys revoke --tenant engineering --owner user-alex --reason "left team"
```

### How reader keys work

- A key looks like `hrk_<env>_v1_<key_id>.<secret>`. Only its SHA-256 hash is
  stored, in the control database table `mcp_api_keys`, with the tenant, the
  owner, an expiry and who issued it. The secret is written once to the
  output file (created exclusively, mode `0600`) and never printed; deliver it
  through your secret-sharing tool and delete the file.
- Every lifetime is bounded: at least 1 hour, and at most 7 days when
  `HARBORRAG_ENV=dev`, 30 days in `staging` and 90 days in `prod`. On a dev
  stack, `--expires-in 30d` is refused and the CLI prints the rule.
- A key is bound to the environment it was issued in and refused elsewhere.
  `mcp.sh` starts the server with the API's `HARBORRAG_ENV` from `env/.env.api`
  for that reason.
- The server looks the key up on **every** request and caches only a key ID
  it found missing, for 5 seconds, so a key created or revoked by the CLI takes
  effect on the next call, on every replica, without a restart. If the
  database cannot be reached, the request is refused.
- The tenant comes from the stored key, never from the client: a call naming
  another `tenant_id` is refused. In the status UI a reader key can load and
  run its own tenant's tools; the configuration editor and API stay
  owner-only.
- In `api_key` mode the owner token from `env/.env.mcp` keeps working beside
  the keys for that owner-only part, but only when
  `HARBORRAG_MCP_READER_TENANT_ID` names one tenant. The token never expires
  and cannot be revoked, and a TLS proxy forwards remote callers to the
  loopback listener, so it is not allowed to read every tenant. If the
  variable is unset or `*`, the server starts with reader keys only and logs a
  `WARNING`; set `HARBORRAG_MCP_READER_TENANT_ID=<tenant>` and restart to get
  the configuration editor back. Leave `HARBORRAG_MCP_BEARER_TOKEN` empty on a
  deployment that must have no owner over HTTP.
- Creating and revoking keys is recorded in the `activity` table. Rotation is
  create a new key, switch the client, revoke the old one; nothing rotates
  keys automatically.

### Where the CLI stores keys

`harborrag auth keys` writes to the same control database as the API, with the
owner credentials. Like every HarborRAG command, it runs inside a repository
checkout: it derives the database address from `env/.env.database` and takes
`HARBORRAG_ENV` from `env/.env.api`, unless `HARBORRAG_CONTROL_DB_URL` or
`HARBORRAG_ENV` is exported. It warns when it would fall back to the local
SQLite default, which no MCP server reads.

The older file-backed key list, `config/mcp/keys.yaml` with hashes in
environment variables, still works with `HARBORRAG_MCP_KEY_STORE=file`, but new
deployments should not use it. The repository ignores that file; copy
`config/mcp/keys.example.yaml` to start one. The server validates the file
strictly at startup and reads it again whenever it changes:

- On a re-read, an entry it cannot use (for example, a new key whose hash
  variable this process was not started with) is skipped with a `WARNING`;
  the other keys keep working.
- If the file is missing, empty or cannot be parsed, every key is denied and an
  `ERROR` is logged until it parses again, so a revocation saved with a typo
  never leaves the revoked key working.

### Shared corpus access

`HARBORRAG_CORPUS_ACCESS_MODE=source_acl` is the code default: a caller reads
only the documents whose current source and document permission snapshots allow
it. The shipped `env-example/.env.mcp.example` sets `tenant_shared` for the
`DEFAULT` tenant, so every caller of that tenant reads its whole published
corpus. Use `tenant_shared` only for a tenant whose published corpus is
intentionally shared among all its readers, and name that tenant with
`HARBORRAG_CORPUS_SHARED_TENANT_ID`. Other tenants keep `source_acl`, even in
the same process. Remove the two lines to return `DEFAULT` to `source_acl`.

A reader key's tenant must match each tool call's `tenant_id`; a caller cannot
select another tenant. Both HTTP modes bind to loopback; put TLS and any remote
access at a reverse proxy on the same host, and list the proxy's host name in
`HARBORRAG_MCP_ALLOWED_HOSTS`.

The owner token (`HARBORRAG_MCP_BEARER_TOKEN`) authenticates a connection but
does not grant corpus access by itself. On the shared tenant it reads the whole
corpus when a tool call names that tenant. On any other tenant it reads only
what its principal holds permissions for, which is nothing until permissions
are imported. Restart the MCP server after you change the corpus lines; a
running server keeps its previous access policy.

`HARBORRAG_MCP_READER_TENANT_ID` limits what the owner token reads, not what it
may administer: the owner keeps the configuration API and the browser editor,
and a request that names no tenant (a catalog load or a tool call) is bound to
that tenant instead of being refused. A tool call naming another tenant is
still rejected with `403`.

## Entity summaries and facets

A **source entity** is one item of a source with everything attached to it,
such as a Jira issue with its comments and attachments. The summary worker can
write a card, a short dossier, for each source entity; `find_entities` and
`facet.*` filters search those cards.

Background summaries need their own approval. For a shared `DEFAULT` corpus,
set `HARBORRAG_TENANT_ID=DEFAULT` and
`HARBORRAG_SUMMARY_PROCESSING_ALLOWED=true`, and change
`HARBORRAG_SUMMARY_PROCESSING_REVISION` whenever that approval changes. The
summarization switch, model and budget of
[graph build](../../configuration/graph-build-config.md#summarization) must
also be configured. Reader keys never authorize model calls. Deployments that
use `source_acl` keep their snapshot-based processing rules.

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
  (`env/.env.temporal`) and the MCP server (`env/.env.mcp`): on the MCP server
  alone, `find_entities` searches an empty index. Nothing is served from the
  point itself: a hit yields a node key, and the summary authority checks that
  binding's permissions and freshness again before releasing any evidence.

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
          - name: story_points
            field: "Story Points"
            type: integer
```

An entity whose issue does not set a declared field has no value for that
facet. Facets are part of the summary policy fingerprint, so editing them
regenerates that scope's source-entity cards and nothing else.

With `HARBORRAG_SUMMARY_ENTITY_INDEX_ENABLED=true`, facets are also written to
the entity point's payload under `facet.<name>` and indexed, so they filter:

- `vector_search` and the runtime retrieval service (the SDK) accept `facet.*`
  keys in `filters`, for
  example `{"facet.stage": "Done", "facet.component": ["billing", "payments"]}`.
  Such a filter selects entities on the entity lane and is taken out of the
  chunk filter, so the semantic lanes stay on instead of falling back to flat
  search.
- `find_entities` ranks whole entities against a question within a facet
  selection and returns each entity's summary, facets and released evidence
  IDs. It is the tool for "which issues are about this feature"; `fetch_evidence`
  on the returned IDs is how the answer gets cited.

## Filter search results

`vector_search`, the runtime retrieval service (the SDK) and chat accept
filters that narrow the search to matching chunks.

### Filter evidence by Jira fields

Facets select whole entities and need the summary pipeline. Evidence chunks can
be filtered directly too: every chunk of a Jira issue document (its summary,
description and comments) carries the issue's typed custom fields under
`fields.<key>`.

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

Values keep their Jira type and match exactly, case included. A scalar is an
equality, a list is "any of", and a mapping of bounds is a numeric range:

```json
{
  "fields.component": "Billing",
  "fields.team": ["Platform", "Payments"],
  "fields.story_points": {"gte": 3}
}
```

A filter matching more than 10,000 issues is rejected with a request to narrow
it. A `fields.*` filter cannot be combined with other `should` alternatives,
and it switches off entity-lane enrichment for that request, so no chunk of a
non-matching issue is fused back in.

The field map and the attachment-to-issue link are written at ingestion, so
documents ingested earlier gain them when they are next reprocessed.

### Filter keys for `vector_search`

`vector_search` and the runtime retrieval service accept three families of keys
in `filters`: the indexed payload keys below, `fields.<key>` and
`facet.<name>`. Any other key is rejected with
`unsupported evidence filter key(s)`. `tenant_id` is never a filter key; the
tenant is the request's own `tenant_id` field.

| Group | Keys |
| --- | --- |
| Document and chunk | `document_id`, `document_version_id`, `record_kind`, `chunk_kind`, `document_kind`, `language`, `relative_path` |
| Connector and source item | `connector_type`, `source_scope_id`, `source_item_id`, `parent_source_item_id`, `attachment_id`, `graph_source_node_key` |
| Connector container | `space_id`, `page_id`, `project_id`, `project_key`, `issue_key` |
| Source descriptor | `status`, `status_category`, `item_type`, `priority`, `assignee`, `reporter`, `labels`, `components`, `created_at`, `last_modified` |

Matching rules:

- A string matches exactly.
- A list matches any of its members; its items must be unique strings.
- `created_at` and `last_modified` take exact ISO-8601 strings, not ranges.
- Every indexed key above matches exactly. A range such as `{"gte": ...}` on
  one of them is rejected with `exact_match_only`.
- Range bounds (`gte`, `gt`, `lte`, `lt`) apply only to `fields.<key>` and
  `facet.<name>` fields stored as numbers.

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

## Explorer MCP UI server

The **HarborRAG Explorer** is an
[MCP App](https://modelcontextprotocol.io/extensions/apps/overview): a tool whose
result is an interactive UI that the client renders in a sandboxed frame. It is
built with FastMCP 4 `FastMCPApp` and [Prefab](https://prefab.prefect.io/docs/welcome)
components, and it runs as its own MCP server, `harborrag-mcp-ui`.

The Explorer is optional. The reader server keeps its eleven tools and never
imports it, its image does not contain it, and `mcp.sh` never starts it. Add
the Explorer to a client as a second server when people want to search the
corpus themselves. Its dependencies, FastMCP Apps and Prefab, come from the
`ui` extra; without that extra `harborrag-mcp-ui` exits with an install hint.

| Tool | Visible to | Purpose |
| --- | --- | --- |
| `open_explorer` | Model | Opens the UI; `query` and `mode` pre-run a search, `tenant_id` preselects a tenant |
| `explorer_search` | App only | Evidence search or entity ranking |
| `explorer_read` | App only | One evidence chunk with its reading window, or a window of a document |
| `explorer_browse` | App only | Pages of documents or sources |
| `explorer_graph` | App only | Resolves a graph node, or expands the neighbourhood around one |

The UI has these tabs:

- **Search** runs `vector_search` or `find_entities`. Select a hit or an
  entity to open its evidence in the Reader. **Ask the assistant about these
  results** sends the top hits, with evidence IDs, to the chat.
- **Reader** shows the full evidence, its section, and the surrounding chunks
  from `get_document_context`. **Send to chat** posts the evidence as a message
  that cites its evidence ID. **Add to conversation context** gives it to the
  model without starting a reply. **Continue reading** pages through the
  document.
- **Documents** and **Sources** page through `list_documents` and
  `list_sources`. Select a document to read it.
- **Graph** resolves a title, provider ID or node key with
  `resolve_graph_nodes`, then draws the `graph_subgraph_search` neighbourhood
  as a diagram. Select a node to expand around it.
- **Tools** lists the reader catalog.

Every Explorer tool calls the same handlers the reader server registers, with
the same configuration file, tenant binding, budgets, output-schema checks and
audit trail. A tab exists only while its reader tool is enabled, and the server
refuses to start when none is.

### Run the Explorer

Run it like the reader server: it accepts the same flags and environment, and
uses the same owner token or reader keys. Over HTTP it listens on port `8011`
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
the read-only accounts' passwords from `env/.env.database`, and never its
`HARBORRAG_CONTROL_DB_URL` line, which holds the host CLI's owner URL:

```bash
uv sync --all-packages --extra ui
uv run harborrag-mcp-ui --check --local-stack-root .
uv run harborrag-mcp-ui --http --local-stack-root .
```

On a server where the package is installed:

```bash
pip install 'harborrag-mcp-server[reader,ui]'
harborrag-mcp-ui --http --env-file /etc/harborrag/reader.env --config /etc/harborrag/mcp.yaml
```

For a stdio client that renders MCP Apps, register both servers:

```json
{
  "mcpServers": {
    "harborrag": {"command": "harborrag-mcp", "args": ["--env-file", "/etc/harborrag/reader.env"]},
    "harborrag-explorer": {"command": "harborrag-mcp-ui", "args": ["--env-file", "/etc/harborrag/reader.env"]}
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
`Authorization: Bearer <HARBORRAG_MCP_BEARER_TOKEN>` and connect. Then open
**Apps** and select `open_explorer`. Point the Inspector at port `8010` to
inspect the reader tools instead.

The Apps sandbox is served over plain `http`. Browse the Inspector at
`localhost` or `127.0.0.1`, not at `[::1]`, or the frame is blocked.

## Tool configuration

`config/mcp/server.yaml` decides which tools are enabled and their defaults and
limits, globally and per tenant. Model provider, endpoint and credential
settings stay in `config/models/models.yaml` and the process environment; the
MCP UI cannot change them.

### Per-tool controls

Each tool takes three controls: `enabled`, `defaults` and `limits`.

```yaml
tools:
  vector_search:
    enabled: true
    defaults:
      top_k: 5
    limits:
      top_k: 10
```

### Tenant overrides

Settings under a tenant ID in the `tenants:` map merge over the global values.
The shipped file has no tenant overrides (`tenants: {}`):

```yaml
tenants:
  engineering:
    tools:
      vector_search:
        defaults:
          top_k: 8
  restricted:
    tools:
      graph_subgraph_search:
        enabled: false
```

This map is the only place for per-tenant tool controls. One runtime setting
also reaches the tools: a tenant's `retrieval.top_k` replaces the
`vector_search` default `top_k`, still capped by the tool's limits; see
[Runtime settings](../../configuration/runtime-settings.md#settings-and-their-levels).

### Environment variable overrides

These four variables override values from the file. They are applied after the
file is loaded and are never written back:

```text
HARBORRAG_MCP_MAX_RESULTS
HARBORRAG_MCP_MAX_ARGUMENT_BYTES
HARBORRAG_MCP_MAX_OUTPUT_BYTES
HARBORRAG_MCP_DISABLED_TOOLS
```

`HARBORRAG_MCP_CONFIG_PATH` is different: it selects *which file* is loaded
rather than overriding a value inside one. The server takes the first that
exists:

```text
HARBORRAG_MCP_CONFIG_PATH  →  config/mcp/server.yaml  →  packaged defaults/mcp.yaml
```

### When changes take effect

| Change | Effect |
| --- | --- |
| Defaults, numeric limits, policy budgets, tenant controls | Enforced on new calls immediately |
| Global tool or schema changes | Reported as `restart_required=true` |

FastMCP fixes the advertised tools and schemas when the process starts, so
restart the server after saving a global change to refresh what clients see in
`tools/list`.

### Validation

The configuration fails closed. It rejects:

- unknown tools or fields
- invalid types
- defaults for required or tenant identity fields
- stale revisions
- limits above compiled safety ceilings

One exception keeps an upgrade from stopping the server. When
`config/mcp/server.yaml` is read at startup or on reload, a numeric default or
limit above a tool's compiled safety ceiling is lowered to that ceiling and
logged as a `WARNING` that names the tool and field. For example, the graph
tools cap `max_depth` at 4 and `max_paths` at 5, so an alpha1 file's
`max_depth: 8` and `max_paths: 20` load as 4 and 5. Lower the values in the
file to silence the warning; saving through the editor still rejects them.

Configuration change audits store only the old and new revision hashes and the
authenticated principal.

Effective defaults come from `config/mcp/server.yaml` and can differ from the
advertised schema defaults. Read `GET /api/tools?tenant_id=<tenant>` rather
than assuming.

## Management API

The local HTTP server also answers a small JSON API, used by the status page.

| Endpoint | Token | Purpose |
| --- | --- | --- |
| `GET /api/config` | Owner | Source and effective settings, revision, active environment overrides, restart state, and whether the file can be saved (`writable`) |
| `PUT /api/config` | Owner | Saves a configuration; takes `configuration` and `expected_revision`. Answers `409` when the revision is stale or the file is read-only |
| `POST /api/config/reload` | Owner | Reloads and validates the YAML file |
| `GET /api/tools?tenant_id=<tenant>` | Reader or owner | The tenant's effective tool catalog. Without `tenant_id`, also the tenants the caller may choose |
| `POST /api/tools/call` | Reader or owner | Runs a named tool with an `arguments` object |

A reader key reaches only its own tenant through the two tool endpoints.

## Use from Python

An application or test can run the server in process. The module-level
`list_tools()` returns the tool catalog as plain dictionaries, with no backend
connection:

```python
from harborrag_mcp_server.server import list_tools

for tool in list_tools():
    print(tool["name"])
```

To call tools, build the server on a reader application and give it an audit
log. It reads the same
`HARBORRAG_*` settings as the server, so the database, object store, vector
store and model variables must be set:

```python
import asyncio
from pathlib import Path

from harborrag_mcp_server.audit import McpAuditLog
from harborrag_mcp_server.server import McpServer
from harborrag_runtime.composition.readers import open_reader_application
from harborrag_runtime.config.settings import RuntimeSettings


async def main() -> None:
    application = open_reader_application(RuntimeSettings())
    server = McpServer(
        invoker=application.invoker,
        references=application.references,
        audit=McpAuditLog(path=Path(".harborrag/mcp-audit.jsonl")),
    )
    await application.start()
    try:
        result = await server.call_tool(
            "vector_search",
            {"query": "publication policy", "tenant_id": "DEFAULT"},
            principal_id="reader-principal",
        )
        print(result)
    finally:
        await application.aclose()


asyncio.run(main())
```

`server.list_tools()` returns `ToolSpec` objects with `.name` and
`.input_schema`. An unknown tool name raises `ValueError`.

## Container image

Build and check the MCP image from the repository root:

```bash
docker build -f deploy/docker/Dockerfile.mcp -t harborrag-mcp .
docker run --rm harborrag-mcp --check
```

The image contains the runtime with the reader extras, the packaged prompt
templates and the repository's `config/` folder, including
`config/models/models.yaml` and `config/mcp/server.yaml`. It runs as the
non-root `harborrag` user, keeps the audit log under that user's home
directory, and uses stdio by default.

An MCP client that starts the container must keep stdin open with `-i` and
provide the protected model environment, a `HARBORRAG_CONTROL_DB_URL` for a
read-only role, read-only object-store keys, and reachable data service
addresses; see
[Read-only database and object-store accounts](#read-only-database-and-object-store-accounts).

The checked-in HTTP launcher publishes its port on `127.0.0.1` only, on
purpose. Run `scripts/deployment/mcp.sh --http` for the status page and
Tool Playground; do not publish an unauthenticated or remotely reachable
development MCP endpoint from a container.

## Read-only database and object-store accounts

The MCP server is the most exposed HarborRAG process: it takes remote reader
keys and tool arguments that a model wrote. So it reads with two accounts of
its own and never gets the Postgres owner or the MinIO root credentials.

| Account | Store | What it may do | Password in `env/.env.database` |
| --- | --- | --- | --- |
| `harborrag_mcp` role | Postgres control database | `SELECT` on the 20 tables the server reads, through the `harborrag_mcp_read` role: the published documents and their versions, source scopes and scans, the topology and summary tables behind the reader tools, `mcp_api_keys`, `setting_overrides` and `setting_revisions`. No other table, no `INSERT`, `UPDATE`, `DELETE`, DDL or row locks, and every session is read-only | `POSTGRES_MCP_PASSWORD` |
| `harborrag-mcp` user | MinIO | Read objects in `harborrag-artifacts` (`s3:GetObject`, `s3:ListBucket`); nothing in `harborrag-raw`, no writes or deletes | `MINIO_MCP_PASSWORD` |

The role cannot read any other table: not the control-plane tables that hold
secrets, connections, people, conversations or jobs, and not the ingestion
task records, which hold source paths and document titles. The server never
reads them. The control-plane migrations create both roles without a password
and grant `harborrag_mcp_read` exactly the tables in `MCP_READER_TABLES`, in
`packages/harborrag-adapters/src/harborrag_adapters/repositories/database/control_plane/reader_grants.py`.
A table that a later migration adds stays closed to the role until a migration
grants it. The migrations also remove any `SUPERUSER`, `CREATEDB`, `CREATEROLE`,
`REPLICATION` or `BYPASSRLS` attribute from both roles, and revoke `CREATE` on
schema `public` from `PUBLIC`. At start-up the server lists the tables its login
can read and refuses to start when one is outside that list. Tables and views
that an extension owns, such as `pg_stat_statements`, are not counted.
`deploy/compose/minio/mcp-reader-policy.json` is the MinIO policy.

### Set the passwords

Run this after the stack has started, so the API has applied the migrations:

```bash
scripts/deployment/dev.sh mcp-access
```

It prints:

```text
Setting the MCP server's PostgreSQL password and MinIO user...
The MCP server reads as harborrag_mcp in PostgreSQL and harborrag-mcp in MinIO.
Start or restart it to use them: scripts/deployment/mcp.sh --http
```

A password that is still blank, as in an `env/.env.database` older than these
accounts, is generated first, with a line such as
`Generated POSTGRES_MCP_PASSWORD in env/.env.database.` The command runs
`ALTER ROLE harborrag_mcp LOGIN PASSWORD` with `psql` as the Postgres owner
inside the `postgres` container, with that statement kept out of the server
log, and `mc` inside the `minio` container. The passwords pass through the
environment and pipes, never on a command line. Every step is safe to repeat.

- **Before the migrations.** On a new database volume the role exists only
  once the API has started, and `mcp-access` stops with
  `ERROR:  harborrag_mcp does not exist yet: start the API once so the migrations create it, then run mcp-access again`.
- **After an upgrade** nothing needs to run again: the migrations keep the
  role's grants in step with the release.
- **To change a password,** edit its value in `env/.env.database`, run
  `scripts/deployment/dev.sh mcp-access`, then restart the server with
  `scripts/deployment/mcp.sh down` and `scripts/deployment/mcp.sh --http`.

Outside a checkout, apply the control-plane migrations first, then:

1. As a role that may alter `harborrag_mcp`, run
   `ALTER ROLE harborrag_mcp LOGIN PASSWORD '<password>'`, with logging of the
   statement turned off.
2. Create a MinIO user and attach a policy made from the policy file.
3. Give the server a `HARBORRAG_CONTROL_DB_URL` for `harborrag_mcp` and that
   user's object-store keys.

The role that runs the migrations needs these privileges on the first upgrade:

- `CREATEROLE`, while either role is missing or its setting, an attribute or
  its membership has to change. Removing `SUPERUSER`, `REPLICATION` or
  `BYPASSRLS` from either role needs a superuser.
- Ownership, or membership in the owner, of each table in `public` on which
  either role holds a grant. The Compose Postgres owner has it.
- Ownership of schema `public`, to revoke `CREATE` from `PUBLIC`. Without it,
  Postgres only warns and `PUBLIC` keeps `CREATE`; revoke it as the schema's
  owner. Postgres 15 and later create `public` without that grant.

A default privilege that grants future tables to either role, and that this
role may not remove, stops the migration with the `ALTER DEFAULT PRIVILEGES`
clause to run as a superuser.

## Security boundaries

- **Read-only accounts.** The server reads Postgres as `harborrag_mcp` and
  MinIO as `harborrag-mcp`; see
  [Read-only database and object-store accounts](#read-only-database-and-object-store-accounts).
- **No secrets key.** The server is not given
  `HARBORRAG_SECRETS_ENCRYPTION_KEY`, so it cannot decrypt stored connector
  credentials.
- **Loopback only, with one exception.** The server refuses to bind anything
  but `127.0.0.1`, `localhost` or `::1`, because beyond loopback its tokens
  travel over plain HTTP. The exception is a development container: with
  `HARBORRAG_ENV=dev`, `HARBORRAG_MCP_ALLOW_INSECURE_BIND=true` and
  `HARBORRAG_MCP_ALLOWED_HOSTS`, the server listens on every interface of the
  container's own network. The launcher's Compose file sets these, and Docker
  publishes the port on `127.0.0.1` only. Do not set them for a server you
  start outside a container, and do not widen the published port. The owner
  token is for local development only: while it is the only credential, the
  host list may hold only loopback names.
- **Host and Origin are checked.** The HTTP server refuses a request addressed
  to another host name (`421`) or sent from another origin (`403`), which
  stops a web page from reaching it through DNS rebinding. A reverse proxy
  that forwards its own host name must be listed in
  `HARBORRAG_MCP_ALLOWED_HOSTS`, which needs reader keys.
- **Local stdio is the one unauthenticated path.** It opens no listener and
  must be selected explicitly. Every other transport fails closed without an
  authentication provider.
- **Remote or production HTTP requires** TLS, a production JWT/JWKS token
  verifier, and tenant and capability authorization for every service-backed
  tool.
- **Retrieved source text and chat input are untrusted data.** Tool
  descriptions and stored prompt templates contain only developer-written
  instructions.

Every call passes a capability check, JSON-schema validation, argument budgets,
result and output budgets, and an owner-only JSONL audit at
`.harborrag/mcp-audit.jsonl`. The `harborrag-mcp` launch changes the path with
`HARBORRAG_MCP_AUDIT_PATH`; a server you build in Python takes its path from the
`audit=McpAuditLog(path=...)` argument and ignores the variable. Audit
records hold a principal identifier, a digest of the arguments and the
outcome, never the bearer token or raw arguments. See
[Policy and audit status](README.md#policy-and-audit-status) for the full
sequence.

## Next

- [MCP Tools](README.md): the eleven tools, their arguments, and what they
  return.
- [Extending HarborRAG](../../../developers/extending/README.md#application-and-mcp-surfaces):
  keep service tools in `harborrag-mcp-server` and call runtime or service interfaces
  rather than provider clients.
