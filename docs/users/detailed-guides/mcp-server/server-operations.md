# Operate the MCP server

Start and diagnose the HTTP server, manage tenant access, and provision the
read-only accounts. For a first connection, use the [MCP quick start](setup-and-integration.md).

- [Start the HTTP server and check its endpoints](#local-http-and-status-ui)
- [Issue HarborRAG keys for MCP clients](#give-mcp-clients-a-harborrag-key)
- [Find wrapper commands and environment variables](#run-the-wrapper-and-forward-server-options)
- [Build the image](#container-image) or [refresh read-only accounts](#read-only-database-and-object-store-accounts)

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
Postgres as the read-only `harborrag_mcp` role, reads permissions as the
read-only `harborrag_search` login, and signs in to RustFS as the
`harborrag-mcp` user. Those addresses are fixed in
`deploy/compose/docker-compose.mcp.yml` and use no TLS, which the server
accepts only when `HARBORRAG_ENV=dev`. Docker publishes the server on
`127.0.0.1`, on the port `HARBORRAG_MCP_PORT` names.

Use the [HTTP client examples](clients.md#connect-an-http-client) to connect an
assistant or IDE. For browser testing, [run a tool from the playground](#run-tools-from-the-browser).

### Checks before the HTTP server starts

The wrapper first checks that `harborrag-data-network` exists, in stdio mode
too. Without it, it says to run `scripts/deployment/dev.sh data` and exits with
status `2`. `--check` skips this check, because it runs with no network.

Then it runs `harborrag-mcp --http --preflight` once in the foreground. The
preflight loads the settings and connects Postgres, the object store, Qdrant
and the graph store the way the server does at start-up. It also looks up a
key nobody holds through `HARBORRAG_ACCESS_DB_URL`, so a wrong
`harborrag_search` password or a missing grant fails here with
`HarborAuthorizationUnavailableError`, not at the first tool call. Then it
stops. When a step fails, nothing is started and the wrapper exits with status
`2`. The cause is one line:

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
server again. `scripts/deployment/dev.sh up` and `dev.sh api` run it on every
start, so this usually means the stack was started another way, or the step
printed a warning during the start. Compose stops earlier, with
`run scripts/deployment/dev.sh mcp-access to set POSTGRES_MCP_PASSWORD` or
`run scripts/deployment/dev.sh mcp-access to set POSTGRES_SEARCH_PASSWORD`, when
`env/.env.database` has no such value.

When the role can read a table in schema `public` that the server does not
need, write to any table in schema `public`, or create objects in the database,
temporary tables included, or in a schema, the preflight refuses to start and names those tables, the
database and the schemas after the fix. The table checks cover schema `public`
only, where HarborRAG keeps all its tables. A table the role can write is named
as `write <table>`, even one the server reads. A database that the API of this
release has not migrated yet gives, for example:

```text
HarborRAG MCP preflight failed: HarborConfigurationError: Postgres login harborrag_mcp reaches 19 tables, databases or schemas beyond its read-only MCP allow-list; apply the control-plane migrations, which set its grants, or remove the grant, membership or ownership behind each of: document_failures, ingestion_tasks, ...
```

The check covers every role the login may switch to, and a role the login sets
as its default with `ALTER ROLE harborrag_mcp SET role` cannot hide one.

Start the API of the same release, for example with
`scripts/deployment/dev.sh api --build`, so that it applies the migrations, then
start the server again. The server makes the same check every time it starts,
not only in the preflight.

The check judges the login that `HARBORRAG_CONTROL_DB_URL` really signs in with, not
only `harborrag_mcp`. When `HARBORRAG_ENV` is `staging` or `prod`, any login
that reaches more is refused, such as the database owner, a superuser or a
role that may read every table. The line then names that login and tells you to
point `HARBORRAG_CONTROL_DB_URL` at `harborrag_mcp`. In `dev`, a login other
than `harborrag_mcp` is served, and the server logs the warning
`reader.control_login_over_privileged`.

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
| `http://127.0.0.1:8010/mcp` | A HarborRAG key, or the owner token, as the bearer | The MCP transport itself; only a key runs a tool |

The first two are deliberately open so a loopback health check needs no
credential. The page never shows the token, and every tool call and
configuration change behind it needs one. A missing bearer and a rejected one
get the same `401`, with the body
`{"error":"invalid_token","error_description":"invalid API key"}` and the header
`WWW-Authenticate: Bearer error="invalid_token", scope="mcp:read"`.

While too many keys wait to be checked, `/mcp` and `/api` requests get `503` with
`Retry-After: 1` and the body
`{"error":"unavailable: permissions could not be read; retry later"}`. The key may be
valid: send the same request again.

The server answers only requests addressed to `127.0.0.1`, `localhost` or
`::1`. A request with another `Host` header gets `421 Misdirected Request`, and
one with an `Origin` header from another site gets `403 Forbidden Origin`.
To serve another name, such as a reverse proxy's, list it in
`HARBORRAG_MCP_ALLOWED_HOSTS`, separated by commas. A name that is not
loopback is accepted only in `api_key` mode (`HARBORRAG_MCP_AUTH_MODE=api_key`).
`mcp.sh` fixes the list to `127.0.0.1` and `localhost` and ignores a value in
`env/.env.mcp`. Behind a proxy that forwards its own host name, run the installed
`harborrag-mcp` instead.

### Request limits

Each credential, the owner token or a HarborRAG key, may send at most
`HARBORRAG_MCP_RATE_LIMIT` requests per second (default `10`, also the burst)
and have at most `HARBORRAG_MCP_MAX_INFLIGHT` running at once (default `4`).
Both limits count `/mcp` and `/api/tools` together. A request over a limit is
refused at once: `/mcp` answers with JSON-RPC error `-32000`, and `/api/tools`
with `429` and a `Retry-After` header. stdio, `/healthz` and the status page
are not limited, and each server process, such as the Explorer server, keeps
its own budgets.

To raise a limit, set its variable in `env/.env.mcp` and run
`scripts/deployment/mcp.sh --http` again, which recreates the container; `0`
turns that limit off, and any value that is not `0` or a positive integer stops
the launcher.

### Run tools from the browser

The Tool Playground on the status page runs any tool by hand. Each step
unlocks the next:

1. Open `http://127.0.0.1:8010/`.
2. Under **Connect**, enter your HarborRAG key and select **Connect**. The
   owner token from `env/.env.mcp` connects too, but it only administers the
   server: every tool it runs answers `403` with
   `{"error": "tool calls need a HarborRAG key"}`.
3. Under **Choose a tenant**, pick one. A key gets its own tenant. A key whose
   grants reach every tenant, and the owner token, get every tenant that holds
   content, and **Other tenant...** to type another. A single tenant is chosen
   for you.
4. Pick a tool from the list. Its required arguments are shown, and the others
   are under **More options**.
5. Fill in the arguments and select **Run tool**. The tenant from step 3 is
   sent as `tenant_id`, so the form does not ask for it. The result appears in
   the panel on the right.

For the owner token and a key that reaches every tenant, the list holds every
tenant that has a source scope in the database. It also holds the tenants from
the server settings: `HARBORRAG_TENANT_ID` (`DEFAULT` when unset) and the
tenants that `config/mcp/server.yaml` overrides. If the database does not
answer within two seconds, the list holds the settings tenants only and the
server logs a warning. A tenant outside a key's grants answers `404`, like one
that does not exist. A `tenant_id` must be 1 to 128 ASCII letters, digits, `.`,
`_` or `-`, starting with a letter or digit; any other, such as `*`, answers
`422`.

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
[Tool configuration](tool-configuration.md#tool-configuration).

The wrapper mounts `config/` read-only in the container. There the page
disables **Save** and says so, and `PUT /api/config` answers `409`. Edit
`config/mcp/server.yaml` in the checkout and select **Reload YAML**. **Save**
works where the server can write its configuration file, such as
`harborrag-mcp --http` from an installed package.

<a name="tenant-bound-reader-keys-and-shared-corpus-access" id="tenant-bound-reader-keys-and-shared-corpus-access"></a>

## Give MCP clients a HarborRAG key

Every tool call runs for a **HarborRAG key**: a secret with an expiry that acts
for a person or a service group, and reads only what that group's grants cover.
The same key works on the HTTP API and on the MCP server, in both auth modes. An
MCP client sends it as its bearer token over HTTP, or sets it in
`HARBORRAG_MCP_API_KEY` for a stdio server; see
[Connect an MCP client](clients.md). Keys moved from an earlier release keep
working. An admin issues keys for further people and workloads through the
admin API, as [Administer Access](../../access-administration.md) describes.

The owner token, `HARBORRAG_MCP_BEARER_TOKEN`, only administers this server's
configuration. It reads no data, so do not hand it to readers.

<a name="issue-list-and-revoke-reader-keys" id="issue-list-and-revoke-reader-keys"></a>

### Issue, list and revoke HarborRAG keys

1. Put the control database DSN, with the owner credentials, in a file only you
   can read, and point `HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE` at it.
   `auth bootstrap-admin` and every `auth keys` command refuse to start without
   it. Write the DSN with an editor rather than `echo`, so the password stays
   out of your shell history:

   ```bash
   install -d -m 700 ~/.harborrag
   install -m 600 /dev/null ~/.harborrag/management.dsn
   ${EDITOR:-vi} ~/.harborrag/management.dsn
   export HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE=~/.harborrag/management.dsn
   ```

   The file holds one line, `postgresql+asyncpg://USER:PASSWORD@localhost:5432/DATABASE`.
   With the Compose stack, `USER`, `PASSWORD` and `DATABASE` are `POSTGRES_USER`,
   `POSTGRES_PASSWORD` and `POSTGRES_DB` in `env/.env.database`.

2. Inside your repository checkout, create the tenant's first admin, who gets
   the first key. `auth bootstrap-admin` requires `--tenant`, `--email`,
   `--name` (the admin's display name) and `--expires-in`. `--tenant` names the
   tenant the key may read and never defaults. It must be 1 to 128 ASCII letters,
   digits, `.`, `_` or `-`, starting with a letter or digit; any other ID is refused
   with exit code 2 before anything is written. A well-formed but mistyped tenant
   ID creates a new tenant with a live admin key, so check the ID before you run
   the command:

   ```bash
   uv run harborrag auth bootstrap-admin \
     --tenant engineering --email admin.user@example.com --name "Admin User" --expires-in 7d
   ```

   It creates the admin user, an admin group named `tenant-admins` with an
   admin grant on the whole tenant, and the user's key, and prints their IDs
   and the key's environment. That environment is `HARBORRAG_ENV`, or `dev`
   when it is not set; a server in another environment refuses the key.
   The secret is written to `~/.harborrag/keys/admin.key`; the directory is
   created with mode `0700` when it is missing. `--key-name` names the key and
   its file, `--group-name` the group, and `--secret-output` picks another new
   file. `--migrate` applies pending control-plane migrations when the database
   is behind this release.

   A second `bootstrap-admin` for the same tenant is refused with exit code 4
   while any group holds an admin grant on the whole tenant. Keep the bootstrap
   key with the admin and do not hand it to other people or workloads; the
   admin issues their keys through the admin API, as
   [Administer Access](../../access-administration.md) describes.

List a tenant's keys, revoke one key by its ID, or revoke every active key of
one owner in a tenant:

```bash
uv run harborrag auth keys list --tenant engineering
uv run harborrag auth keys revoke --key-id 0123456789abcdef01234567 --reason "laptop lost"
uv run harborrag auth keys revoke --tenant engineering --owner user-alex --reason "left team"
```

`--owner` takes the owner that `auth keys list` shows: `user:<user_id>` for a
person's key, `group:<group_id>` for a group's key, or the old owner of a key
moved from an earlier release, such as `user-alex`. `group:<group_id>` also
revokes the moved keys in that group.

### Give an admin a new key

When the admin's key has expired, or you revoked it after a lost laptop, the
tenant still has its admin, and `bootstrap-admin` without `--reissue` stays
refused. Issue that admin a new key with `--reissue`, also shortly before a key
expires. It revokes no key, so revoke a lost one with `auth keys revoke` first:

```bash
uv run harborrag auth bootstrap-admin --reissue \
  --tenant engineering --email admin.user@example.com --expires-in 7d --key-name admin-2
```

- The user named by `--email`, in any case, must be in a group with an admin
  grant on the whole tenant. It gets a new personal key; no user, group or
  grant is created, and the command prints the user ID, the key ID, its expiry
  and the file holding the secret.
- `--name` and `--group-name` are refused with `--reissue`.
- An email that names no such admin in the tenant answers `not_found` with exit
  code 3 and writes nothing.
- The secret goes to a new file, as for the first key. The first key's file,
  `~/.harborrag/keys/admin.key`, usually still exists, so pass a new
  `--key-name` or `--secret-output`.
- The audit log records the new key as `key.issued` by
  `system:bootstrap:<operator>`.

<a name="how-reader-keys-work" id="how-reader-keys-work"></a>

### How HarborRAG keys work

- A key looks like `hrk_<env>_v1_<key_id>.<secret>`. Only its SHA-256 hash is
  stored, in the control database table `acl_api_keys`, with the tenant, the
  owner, an expiry and who issued it. The secret is written once to the
  output file (created exclusively, mode `0600`) and never printed; deliver it
  through your secret-sharing tool and delete the file.
- A key acts for its owner, which the MCP server reports as the caller, and
  `whoami` returns. A key moved from an earlier release keeps its old owner,
  such as `user-alex`, so its conversations stay its own; `whoami` shows it as
  `legacy_owner`.
- Every lifetime is bounded: at least 1 hour, and at most 7 days when
  `HARBORRAG_ENV=dev` and 90 days in `staging` and `prod`. On a dev
  stack, `--expires-in 30d` is refused and the CLI prints the rule.
- A key is bound to the environment it was issued in and refused elsewhere.
  `mcp.sh` starts the server with the API's `HARBORRAG_ENV` from `env/.env.api`
  for that reason, and a stdio server whose key was issued for another
  environment [refuses to start](#start-up-refusals).
- Each server process resolves a key through `HARBORRAG_ACCESS_DB_URL` and
  keeps its groups and grants for at most 60 seconds, so a revocation or a
  changed grant takes effect within a minute, on every replica, without a
  restart. The HTTP API and the MCP server are separate processes, so for up to
  that minute they can disagree.
- If the permission store cannot be read, a well-formed key still opens its
  MCP session, and every call answers
  `unavailable: permissions could not be read; retry later` until the store
  answers again.
- The tenant comes from the key's grants, never from the client. A call that
  names no `tenant_id` runs in the key's own tenant, and one that names a tenant
  outside the grants answers `not_found: not found`. In the status UI a key can
  load and run tools in the tenants its grants reach; the configuration editor
  and API stay owner-only.
- The owner token from `env/.env.mcp` is accepted beside the keys for that
  owner-only part. In `local` mode it is required, and the server answers
  loopback host names only. In `api_key` mode it is ignored with a warning
  unless `HARBORRAG_MCP_ALLOW_OWNER_TOKEN=true`. With that setting any client
  that reaches the server may present it, including the remote callers a TLS
  proxy forwards, and it lists every tenant's ID and edits the configuration
  for all of them. It never expires, cannot be revoked and reads no data, so
  turn it on only for as long as you edit the configuration.
- Issuing and revoking keys is recorded in the access audit log, the
  `acl_audit_log` table. A revocation by `auth keys revoke` is recorded as
  `key.revoked` by `system:cli`, with the operator who ran the command; the
  reason stays on the key. Nothing rotates keys automatically.

### Watch access decisions

With [telemetry export on](../../../developers/deployment/README.md#turn-telemetry-export-on),
the server and the MCP Explorer (`harborrag-mcp-ui`) record the access decision of each
call of a served tool, as the API does for each protected request that reaches its key
check. A few calls record none, such as one refused before its key could be resolved.
[Check access telemetry end to end](../../../developers/deployment/observability-runbooks.md#check-access-telemetry-end-to-end)
lists them, with the fields of a record and a check that the data arrives. A decision
counts in `harborrag_access_decisions_total` and writes one `access.decision` log event.
The final check counts the candidates it drops in
`harborrag_access_final_check_dropped_total`. Both hold IDs, counts, codes and durations
only, never a key, a query or document text. Two alerts watch the drops:
[`HarborRAGAccessDriftOutOfGrant`](../../../developers/deployment/observability-runbooks.md#access-drift-out-of-grant)
and
[`HarborRAGFinalCheckDropped`](../../../developers/deployment/observability-runbooks.md#final-check-dropped).
The log's OTLP exporter strips exception text and tracebacks, so they never reach Loki.
Console tracebacks can still print exception text: a deployment that ships container
stdout to a log store should treat that stream as sensitive.

### Where the CLI stores keys

`harborrag auth bootstrap-admin` and `harborrag auth keys` write to the same
control database as the API, with the owner credentials. They read that
database's DSN from the file `HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE` names,
which must be readable only by you (mode `0600`), so the DSN never appears in
argv or shell history. That DSN wins over `HARBORRAG_CONTROL_DB_URL` and
`env/.env.database`, and the commands refuse to start without it. Like every
HarborRAG command, they run inside a repository checkout and take
`HARBORRAG_ENV` from `env/.env.api` unless `HARBORRAG_ENV` is exported.

The key file of earlier releases, `config/mcp/keys.yaml` with hashes in
environment variables, is gone, and the server
[refuses to start](#start-up-refusals) while its settings are set. Give each
caller of the old file a HarborRAG key.

### Start-up refusals

`harborrag-mcp` checks these settings before it serves, on both transports and
with `--preflight`. A refused setting prints one line that names the variable
and exits with status `2`. The line never prints a key, a token or any part of
a database URL. It may show a value that is not secret, such as a host name or
an environment:

- `HARBORRAG_MCP_KEY_STORE` is set to anything but `postgres`.
- `HARBORRAG_MCP_READER_TENANT_ID` has a value.
- `HARBORRAG_CORPUS_ACCESS_MODE` or `HARBORRAG_CORPUS_SHARED_TENANT_ID` has a
  value, whatever the case of its name. Both were removed in 2.1.0; see
  [Remove the shared-tenant settings](../../upgrading/2.1.0.md#9-remove-the-shared-tenant-settings).
- A stdio server's `HARBORRAG_MCP_API_KEY` is missing, is not a HarborRAG key,
  or holds a key issued for another environment than the server's
  `HARBORRAG_ENV`. The line names both environments.
- An HTTP bind, host name list or owner token that the auth mode does not
  allow, as [Checks before the HTTP server starts](#checks-before-the-http-server-starts)
  and [Security boundaries](#security-boundaries) describe.
- `HARBORRAG_CONTROL_DB_URL` or `HARBORRAG_ACCESS_DB_URL` cannot be used. Start
  each URL with `postgresql+asyncpg://`, and percent-encode the characters of
  the password that have a meaning in a URL, such as `@`, `:`, `/` and `%`.
- The server cannot be built from its other settings or its tool configuration,
  for example because `HARBORRAG_ENV` is `staging` or `prod` and
  `HARBORRAG_ACCESS_DB_URL` is missing, or because the configuration disables
  every tool that `harborrag-mcp-ui` shows.

For the last two, `--preflight` prints the same reason and exits with status
`1`.

A preflight that loads its settings but cannot reach a backend or read the
permission store prints its one line and exits with status `1`. `mcp.sh`
exits with status `2` in both cases.

Some problems show only when the server connects, such as a database that does
not answer, a database login that reaches too much, or a `HARBORRAG_QDRANT_URL`
that is not a valid URL. `--preflight` prints its one line for these too, but
`harborrag-mcp` without it ends with a traceback and status `1`.

<a name="shared-corpus-access" id="shared-corpus-access"></a>

### What an MCP call reads

An MCP call reads only the projects and sources its key's grants cover, in the
tenant the call resolves to. For a group to read a whole tenant, give it a reader
grant on the tenant; see [Administer access](../../access-administration.md).
Run `whoami` to see a key's grants, `list_sources` for the sources they reach,
and search over MCP or `POST /v1/search` for the passages they cover.

Both HTTP modes bind to loopback; put TLS and any remote access at a reverse
proxy on the same host, and list the proxy's host name in
`HARBORRAG_MCP_ALLOWED_HOSTS`.

## Run the wrapper and forward server options

The wrapper runs the server in the `harborrag-mcp` container from
`deploy/compose/docker-compose.mcp.yml` and builds the image the first time.
The container joins the Docker network of the data services, so start those
first. Only `--check` runs without them.

| Command | Behavior |
| --- | --- |
| `mcp.sh [OPTION...]` | Stdio server (`docker compose run -T -e HARBORRAG_MCP_API_KEY`) for the key in the caller's `HARBORRAG_MCP_API_KEY`, which no other container receives; options are forwarded to `harborrag-mcp` |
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

The database file supplies the database name and the passwords of the server's
read-only accounts; the MCP file is required and the model file is optional.
Compose reads the files as data, so no shell code in an env file runs. A model
variable that no file sets is named before the server starts; see [Checks before
the HTTP server starts](#checks-before-the-http-server-starts).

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
provide its HarborRAG key in `HARBORRAG_MCP_API_KEY`, the protected model
environment, a `HARBORRAG_CONTROL_DB_URL` for `harborrag_mcp` or a login that
reaches no more than it does, a
`HARBORRAG_ACCESS_DB_URL` for `harborrag_search`, read-only object-store keys,
and reachable data service addresses; see
[Read-only database and object-store accounts](#read-only-database-and-object-store-accounts).
`docker run --rm harborrag-mcp --check` needs none of them.

The checked-in HTTP launcher publishes its port on `127.0.0.1` only, on
purpose. Run `scripts/deployment/mcp.sh --http` for the status page and
Tool Playground; do not publish an unauthenticated or remotely reachable
development MCP endpoint from a container.

## Read-only database and object-store accounts

The MCP server is the most exposed HarborRAG process: it takes remote reader
keys and tool arguments that a model wrote. So it reads with read-only accounts
and never gets the Postgres owner or the RustFS root credentials. Neither the
`mcp.sh` wrapper nor `harborrag-mcp --local-stack-root` passes them on: from
`env/.env.database` the server gets only the database name and the three
passwords below, and under `--local-stack-root` also the published ports.

| Account | Store | What it may do | Password in `env/.env.database` |
| --- | --- | --- | --- |
| `harborrag_mcp` role | Postgres control database | `SELECT` on the 20 tables the server reads, through the `harborrag_mcp_read` role: the published documents and their versions, source scopes and scans, the topology and summary tables behind the reader tools, the API keys in `acl_api_keys`, `setting_overrides` and `setting_revisions`. Sessions start read-only by default, but a session may turn that off, so the grants are what keep the role from writing: the server refuses to start while the role, or any role it may switch to, can read another table in schema `public`, write to any table in schema `public` (`INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`, `REFERENCES`, `TRIGGER`, or `UPDATE` on a sequence that fills a table), owns a table there, or can create objects in the database, temporary tables included, or in a schema | `POSTGRES_MCP_PASSWORD` |
| `harborrag_search` login | Postgres control database | Permission lookups, through the `harborrag_access_read` role: `SELECT` on the access tables, never on the user table or the audit log. The API uses the same login outside `dev`. The server reaches it through `HARBORRAG_ACCESS_DB_URL`; see [Set the access database login](../../upgrading/2.1.0.md#4-set-the-access-database-login) | `POSTGRES_SEARCH_PASSWORD` |
| `harborrag-mcp` user | RustFS | Read objects in `harborrag-artifacts` (`s3:GetObject`, `s3:ListBucket`); nothing in `harborrag-raw`, no writes or deletes | `RUSTFS_MCP_PASSWORD` |

The `harborrag_mcp` role cannot read any other table: not the control-plane tables that hold
secrets, connections, people, conversations or jobs, and not the ingestion
task records, which hold source paths and document titles. The server never
reads them. The control-plane migrations create `harborrag_mcp` and
`harborrag_mcp_read` without a password and grant `harborrag_mcp_read` exactly
the tables in `MCP_READER_TABLES`, in
`packages/harborrag-adapters/src/harborrag_adapters/repositories/database/control_plane/reader_grants.py`.
A table that a later migration adds stays closed to the role until a migration
grants it. The migrations also remove any `SUPERUSER`, `CREATEDB`, `CREATEROLE`,
`REPLICATION` or `BYPASSRLS` attribute from `harborrag_mcp` and
`harborrag_mcp_read`, and revoke `CREATE` on
schema `public` from `PUBLIC`. At start-up the server lists the tables in schema
`public` that its login can read and refuses to start when one is outside that
list; tables in other schemas are not checked. Tables and views that an
extension owns, such as `pg_stat_statements`, are not counted.
`deploy/compose/rustfs/mcp-reader-policy.json` is the RustFS policy.

### Set the passwords

`scripts/deployment/dev.sh up` and `scripts/deployment/dev.sh api` do this once
the API is healthy and has migrated the database; `up` then starts the worker. To
run the step on its own, for example on a stack started another way, use:

```bash
scripts/deployment/dev.sh mcp-access
```

It prints:

```text
Setting the MCP server's PostgreSQL passwords and RustFS user...
The MCP server reads as harborrag_mcp and harborrag_search in PostgreSQL and harborrag-mcp in RustFS.
Start or restart the MCP server to use them: scripts/deployment/mcp.sh --http
```

When `up` or `api` runs the step, it prints only the first two lines. If the step
fails there, for example because RustFS is down, the start still succeeds and prints
a warning that tells you to run `scripts/deployment/dev.sh mcp-access` yourself.

A password that is still blank, as in an `env/.env.database` older than these
accounts, is generated first, with a line such as
`Generated POSTGRES_MCP_PASSWORD in env/.env.database.` The command runs
`ALTER ROLE ... LOGIN PASSWORD` for `harborrag_mcp` and `harborrag_search` in
one transaction, with `psql` as the Postgres owner inside the `postgres`
container and those statements kept out of the server log. It creates the RustFS user
with `rc`, RustFS's command-line client, in a `rustfs-cli` container that it removes
afterwards; the first run downloads that image. The passwords pass through the
environment, never on a command line. Every step is safe to repeat.

- **Before the migrations.** On a new database volume the role exists only
  once the API has started, and `mcp-access` stops with
  `ERROR:  harborrag_mcp does not exist yet: start the API once so the migrations create it, then run mcp-access again`.
  `dev.sh up` runs the step after the API is healthy, so this happens only when
  you run `mcp-access` on its own. On a database that `0053` has not migrated
  yet, it stops with the same message for `harborrag_search`, and neither
  password changes.
- **After an upgrade** the migrations keep the role's grants in step with the
  release; the step only sets the passwords again.
- **To change a password,** edit its value in `env/.env.database`, run
  `scripts/deployment/dev.sh mcp-access`, then restart the server with
  `scripts/deployment/mcp.sh down` and `scripts/deployment/mcp.sh --http`.
  When `HARBORRAG_ACCESS_DB_URL` in `env/.env.api` signs in as `harborrag_search`, put the
  new `POSTGRES_SEARCH_PASSWORD` there too, using only letters, digits and `. _ ~ -`, and
  restart the API. Until both match, `mcp-access` stops before it changes the role.

Outside a checkout, apply the control-plane migrations first, then:

1. As a role that may alter `harborrag_mcp` and `harborrag_search`, run
   `ALTER ROLE harborrag_mcp LOGIN PASSWORD '<password>'` and
   `ALTER ROLE harborrag_search LOGIN PASSWORD '<password>'`, each with its own
   password and with logging of the statements turned off.
2. Create a user in the object store and attach a policy made from the policy file.
3. Give the server a `HARBORRAG_CONTROL_DB_URL` for `harborrag_mcp`, a
   `HARBORRAG_ACCESS_DB_URL` for `harborrag_search`, as
   [Set the access database login](../../upgrading/2.1.0.md#4-set-the-access-database-login)
   describes, and that user's object-store keys.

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

- **Read-only accounts.** The server reads Postgres as `harborrag_mcp`,
  permissions as `harborrag_search` and RustFS as `harborrag-mcp`; see
  [Read-only database and object-store accounts](#read-only-database-and-object-store-accounts).
- **No secrets key or owner credentials.** The server does not get
  `HARBORRAG_SECRETS_ENCRYPTION_KEY`, so it cannot decrypt stored connector
  credentials, nor the Postgres owner and RustFS root credentials. The `mcp.sh`
  container is never given them, and `--local-stack-root` and `--env-file`
  leave them out when a file holds them. Two things still pass them on: a value
  already exported in the shell that starts the server, and a
  `HARBORRAG_CONTROL_DB_URL` or `HARBORRAG_ACCESS_DB_URL` line that contains or
  references the owner's password. Avoid both.
- **Loopback only, with one exception.** The server refuses to bind anything
  but `127.0.0.1`, `localhost` or `::1`, because beyond loopback its tokens
  travel over plain HTTP. The exception is a development container: with
  `HARBORRAG_ENV=dev`, `HARBORRAG_MCP_ALLOW_INSECURE_BIND=true` and
  `HARBORRAG_MCP_ALLOWED_HOSTS`, the server listens on every interface of the
  container's own network. The launcher's Compose file sets these, and Docker
  publishes the port on `127.0.0.1` only. Do not set them for a server you
  start outside a container, and do not widen the published port. `local`
  mode always accepts the owner token, so its host list may hold only
  loopback names.
- **Host and Origin are checked.** The HTTP server refuses a request addressed
  to another host name (`421`) or sent from another origin (`403`), which
  stops a web page from reaching it through DNS rebinding. A reverse proxy
  that forwards its own host name must be listed in
  `HARBORRAG_MCP_ALLOWED_HOSTS`, which needs `api_key` mode.
- **Every tool call has a key.** Over HTTP the bearer is checked as a HarborRAG
  key on every request. Local stdio opens no listener, must be selected
  explicitly, and acts for the key in `HARBORRAG_MCP_API_KEY`; without a
  well-formed key of its own environment it
  [refuses to start](#start-up-refusals). Every transport fails closed without
  an authentication provider.
- **Remote HTTP requires** TLS at a reverse proxy and `api_key` mode. Each
  call reads only what its key's grants cover.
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
