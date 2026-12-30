# CLI reference

Use `harborrag` to manage connections, run ingestions and ask questions from a
terminal. Run the examples from a [configured checkout](#run-from-a-repository-checkout)
with `uv run harborrag`.

## Find a command

| Task | Command | Details |
| --- | --- | --- |
| Check the stack | `uv run harborrag doctor` | [Check the setup](#check-the-setup) |
| Find a connection | `uv run harborrag connections list` | [Manage projects and connections](#manage-projects-and-connections) |
| Ingest the example folder | `uv run harborrag ingestions start default/harborrag-workspace --wait` | [Run and control ingestion](#run-and-control-ingestion) |
| Follow an existing run | `uv run harborrag ingestions get INGESTION_ID --watch` | [Follow a run](#follow-a-run) |
| Ask about indexed documents | `uv run harborrag chat "How is ingestion configured?"` | [Ask a grounded question](#ask-a-grounded-question) |
| Read runtime settings | `uv run harborrag settings get --effective` | [Read and change runtime settings](#read-and-change-runtime-settings) |

For all arguments and flags, see the [CLI command reference](commands.md) or run
`uv run harborrag <command> --help`.

## How the CLI maps to the HTTP API

The CLI is a second way to call the operations behind the HTTP API. A command takes the
same input as its route, runs the same validation, tenant and role checks, prints the
same JSON and fails with the same error codes. In 2.0.1 the CLI runs in **local mode**:
it calls the operations in its own process, against the control database, Temporal and
the stores the checkout's environment names, so it needs no running API.

In local mode the CLI acts as the principal `cli:<os-user>`, with the role `owner` in
the tenant the command acts in and in no other. The projects and connections it
writes, and the runs it starts through Temporal, record that principal in
`created_by`, `updated_by` and `triggered_by`. `harborrag me` shows it, with the
tenant the other commands act in, resolved as [Global options](#global-options)
describes:

```bash
uv run harborrag me -o yaml
```

```yaml
principal: cli:alex
tenant_id: DEFAULT
mode: local
```

`harborrag me` describes the local operator, not a key. Over HTTP, `GET /v1/me` describes
the key that made the request: `principal_id`, `caller_kind`, `user_id` (`null` for a
service key), `key_id`, `tenant_id`, `group_ids`, `grants` (each with `grant_id`,
`group_id`, `tenant_id`, `project_id`, `source_id`, `all_tenants` and `role`), `role`,
the highest role among the grants or `null`, and `legacy_owner`, the old owner such as
`user-alex` that a key moved from an earlier release acts for, else `null`. It carries
no name, email or key secret.

### Find the HTTP route of a command

The [CLI command reference](commands.md#commands-and-their-http-routes) lists the
operation and HTTP route each command calls, the
[CLI-only commands](commands.md#cli-only-commands) and the
[HTTP-only operations](commands.md#http-only-operations), each with the reason. Those
tables are generated from the CLI's command registry and the OpenAPI export, so they
match the code. `ingestions start --inline` is CLI-only too: it runs the pipeline in the
CLI's process without Temporal, for development.

### Names, bodies and connection refs

- Query parameters become flags with the same name in kebab case: `project_id` is
  `--project-id`, `connection_ref` is `--connection-ref`.
- A command that sends a body reads the HTTP JSON from `-f FILE`, as JSON or YAML;
  `-f -` reads it from stdin. A few flags set common fields, such as `--project-name`.
  Setting the same field with a flag and in the file is a usage error.
- A connection is named by its ref, `PROJECT_ID/CONNECTION_ID`, the same value as
  `connection_ref` over HTTP, such as `default/harborrag-workspace` or
  `engineering/jira-main`. A bare key such as `harborrag-workspace` is refused:

  ```text
  Invalid value for REF: expected PROJECT_ID/CONNECTION_ID, for example default/harborrag-workspace; list them with harborrag connections list
  ```

  A `CONNECTION_ID` that breaks the ID rules, such as `Bad_ID!`, is
  `422 validation_error` on `connection_id`, exit 2, before any lookup, as over HTTP.

- `create` sends `If-None-Match: *`, so it fails with `412` when the project or
  connection exists, and with `409 already_exists` when the schedule does. `update` reads
  the current `ETag` and sends it as `If-Match`, so it fails with `412` when someone
  changed the resource in between; `--if-match ETAG` pins one you read earlier.
- `projects update` and `connections update` replace the body, as the `PUT` does. A
  project field you leave out is cleared, so pass `--project-name` on every update.
- Lists take `--limit` (1 to 100, default 20) and `--cursor` like HTTP. `--all` follows
  `next_cursor` and prints every page as one `{"items": [...], "next_cursor": null}`.

## Global options

Every command takes these options, except that `doctor` and `acl canary-reset` have no
`--tenant`: they do not act in one tenant. The options carry what an HTTP call carries in
its headers. Give them after the command, as in
`uv run harborrag connections list -o json`: before the command they are an unknown
option.

| Option | Environment variable | Default | HTTP equivalent |
| --- | --- | --- | --- |
| `--tenant TENANT_ID` | `HARBORRAG_TENANT_ID` | the profile's tenant, else the `HARBORRAG_TENANT_ID` line of the checkout's `env/.env.api`, else `DEFAULT` | `X-Tenant-Id` |
| `-o`, `--output FORMAT`: `table`, `json` or `yaml` | `HARBORRAG_OUTPUT` | the profile's format, else `table` when stdout is a terminal and `json` otherwise | the response body |
| `--profile NAME` | `HARBORRAG_PROFILE` | `default` | none |
| `--config PATH` | none | `~/.config/harborrag/config.yaml` | none |
| `-y`, `--yes` | none | ask before a risky action | none |

A flag beats its environment variable, which beats the profile, which beats the built-in
default. `HARBORRAG_TENANT_ID` is also the default tenant of the API and the workers, so
the three act in the same tenant unless you pass `--tenant`. An exported
`HARBORRAG_TENANT_ID`, for example from sourcing the API's env file, therefore outranks
a profile's `tenant`. The `HARBORRAG_TENANT_ID` line of a checkout's `env/.env.api` is
the last default before `DEFAULT`: the CLI acts in the stack's tenant without exporting
anything, and a profile's `tenant` still outranks it. Commands that use the resolved
tenant exit with code 2 before they run if its ID is `*`, is longer than 128 characters or
holds whitespace, a control character or an invisible character such as a zero-width space.
`auth keys revoke --key-id` and `acl canary-reset` ignore the default tenant.

Three options belong to `harborrag` itself and go before the command: `--no-color` turns
color off (as `NO_COLOR=1` does), `--project DIR` names a project directory (see
[Choose the project directory](#choose-the-project-directory)), and `--version` prints
the installed version and exits 0, ignoring any command after it:

```bash
uv run harborrag --version
```

```text
harborrag 2.0.1
```

`--version` reads no project, environment file or database, so it works from any
directory. `--install-completion` installs shell completion, and `--show-completion`
prints it to copy or customize.

### Set defaults in a profile

A profile sets a default tenant and output format. The config file holds one mapping,
`profiles`, from a profile name to the keys `tenant` and `output`:

```yaml
profiles:
  default:
    output: yaml
  engineering:
    tenant: engineering
    output: json
```

The CLI reads `default` unless `--profile` or `HARBORRAG_PROFILE` names another. A
missing file, or a missing `default` profile, sets nothing. A named profile the file
does not have, an unknown key, or a remote-mode key (`api_url`, `api_key`, which arrive
in 2.1.0) stops the command with a usage error, exit 2:

```text
remote mode (api_url) arrives in v2.1.0
```

### Confirm a write into a new tenant

A tenant ID names the tenant's storage, and the first write into a tenant creates it, so
a typo in `--tenant` would create a tenant. Before a write into a tenant that holds no
data, the CLI asks:

```text
Tenant `engineering` has no data yet; this creates it. Continue? [y/N]:
```

Without a terminal on stdin the command stops instead, with exit 2:
``Tenant `engineering` has no data yet; pass --yes to create it.`` Pass `--yes` in a
script that means to create the tenant. Answering no exits 1. This check runs only in
the CLI; the HTTP contract does not change.

`projects delete`, `connections delete` and `schedules delete` ask too, before they remove
anything, and need `--yes` without a terminal; without it the command stops with exit 2.

## Read the output

`-o json` prints the HTTP response body, serialized with the route's own response
model, so a script reads the CLI and the API the same way. `-o yaml` prints the same
object as YAML. `-o table` prints a readable view of it: a list shows its main columns,
and one resource prints as a tree. In a terminal, for example:

```bash
uv run harborrag connections list --project-id default --source-type local_file
```

```text
  connection_ref                name                  source_type   status   updated_at
 ────────────────────────────────────────────────────────────────────────────────────────────────────────
  default/harborrag-workspace   harborrag-workspace   local_file    active   2026-11-05T03:45:36.924071Z
```

When more pages follow, the table ends with a hint such as `More: --cursor <cursor>`.
Without a terminal, for example in a pipe, the default is `json`.

- A secret reads back as its status, `{set, last4, updated_at, from}`, never its value.
- A write prints the resource it returns; a `202` prints the job or the ingestion it
  started.
- A `204` prints nothing in JSON and YAML, and `Done.` in a table.

## Read errors and exit codes

Errors go to stderr. With `-o json`, an operation's error is the HTTP error envelope,
with the same `code` as the route and the invocation's `trace_id`:

```bash
uv run harborrag connections get default/no-such -o json
```

```json
{
  "error": {
    "code": "not_found",
    "message": "connection 'no-such' not found",
    "details": null,
    "trace_id": "86f50f0d085e44afa5146d8f4f477be7"
  }
}
```

`-o yaml` prints the same envelope as YAML. In table mode the error is one line, with
each field issue of a validation error and the first eight characters of the trace ID:

```text
error 404 not_found: connection 'no-such' not found (trace 3877634d…)
```

A project that cannot be used is reported the same way, as `internal_error` with exit
code 1: no project found, a `--project` directory without `harborrag.yaml`, or an
unknown key under `runtime:`. The CLI finds this before it parses the command, so it
takes the format from the last `-o`, then `HARBORRAG_OUTPUT`, then the terminal default,
and never from a profile. In table mode the error is the plain line
`harborrag: MESSAGE`; see [Run from a repository checkout](#run-from-a-repository-checkout).

A usage error is reported before any operation runs, as Click's usage message in every
output format, and exits 2. That covers an unknown option, a malformed ref, a body file
that does not validate, a profile that cannot be used, and a write into an empty tenant
without a terminal or `--yes`.

| Exit code | Meaning | HTTP status |
| --- | --- | --- |
| `0` | Success | 2xx |
| `1` | Anything else, such as an internal error | 500 |
| `2` | Bad input, or the request is not supported | 400, 413, 422, 501, and usage errors |
| `3` | Not found | 404 |
| `4` | Conflict with the current state | 409, 412 |
| `5` | Not allowed | 401, 403 |
| `6` | Unavailable, try later | 429, 503, 504 |
| `8` | The thing the command checked failed: the run that `--wait` or `--watch` followed ended `failed` or `cancelled`, or `connections test` answered `"ok": false` | none |
| `130` | Interrupted with Ctrl-C | none |

Code `8` means the command worked and the thing it checked failed. `connections test`
still prints its body and exits 8 when the body says `"ok": false`, although the route
answers `200`; it exits 0 when `ok` is `true`. It checks a `local_file` folder on the
machine where the CLI runs; see
[Manage projects and connections](#manage-projects-and-connections). A run that
succeeded with some failed items exits 0.

Two commands print outside this envelope and table:

- `doctor` prints its own report and exits 0, 1 or 6 as
  [Check the setup](#check-the-setup) describes.
- `settings export` writes YAML to stdout. With `--file` it writes the file and prints
  `{"file": PATH}` like other commands.

## Run from a repository checkout

The CLI finds the checkout by walking up from the current directory to the nearest
directory that holds `config/sources/connectors.yaml`, and runs from there. `doctor`
walks up the same way, so it gives the same report from any subfolder. When that is not
the current directory and stderr is a terminal, the command says so on stderr:
`harborrag: using repository checkout DIR`. A script that reads stderr does not see the
notice; it is logged at `INFO` instead, so `HARBORRAG_LOG_LEVEL=INFO` shows it. A
relative file path you type, such as `-f body.yaml`, `settings import FILE`,
`settings export --file` or `--config`, still names the file in the directory you ran
the command in. Outside a checkout and without a project directory, every command
except `doctor` stops with exit 1; `doctor` reports the missing project instead. In a
terminal, or with `-o table`, the command prints:

```text
harborrag: no project found. Run it inside a HarborRAG repository checkout, or pass --project DIR for a directory containing harborrag.yaml.
```

With `-o json` or `-o yaml`, with `HARBORRAG_OUTPUT`, or when stdout is not a terminal,
such as in a pipe, it prints the error envelope instead:

```json
{
  "error": {
    "code": "internal_error",
    "message": "no project found. Run it inside a HarborRAG repository checkout, or pass --project DIR for a directory containing harborrag.yaml.",
    "details": null,
    "trace_id": "b22e4257e1e54f35a8a86ba36035f489"
  }
}
```

In a checkout, the CLI reads `env/.env.connector`, `env/.env.parser` and
`env/.env.models` whole. From `env/.env.database` it reads only the RustFS credentials, an
uncommented `HARBORRAG_CONTROL_DB_URL` line and `HARBORRAG_LOCAL_SOURCE_ROOT`. From
`env/.env.api` it reads only `HARBORRAG_TENANT_ID`, as the default tenant described under
[Global options](#global-options). It does not read `env/.env.temporal`. An exported
variable always wins over a file. The CLI refuses to start while the removed
`HARBORRAG_CORPUS_ACCESS_MODE` or `HARBORRAG_CORPUS_SHARED_TENANT_ID` is set, whether your
shell exports it or one of the three files it reads whole sets it. It ignores both lines
in `env/.env.api`. See
[Remove the shared-tenant settings](../upgrading/2.1.0.md#9-remove-the-shared-tenant-settings).

A command that writes refuses the checkout's local SQLite control database (the database
that stores projects, connections and runs), exits 1 and names the fix. That covers
`projects create`, `update` and `delete`; `connections create`, `update` and `delete`;
every `ingestions` command that starts or changes a run; `failures retry`; every
`schedules` command except `list` and `get`; `settings set` without `--dry-run`; and
`settings import --apply`. `settings export` only reads the database, so it runs there
too, with or without `--file`. To point the CLI at the stack's Postgres, uncomment the
`HARBORRAG_CONTROL_DB_URL` line in `env/.env.database` (the template is
`env-example/.env.database.example`). The CLI then also takes
`HARBORRAG_SECRETS_ENCRYPTION_KEY` from that file. If you export the URL instead, export
that key too. Every command migrates that database, so rebuild the images after each pull
before you run a command:

```bash
scripts/deployment/dev.sh up --build
```

### Choose the project directory

A project directory holds a `harborrag.yaml` file from an earlier HarborRAG release. The
CLI still runs such a directory. Name it with the global `--project DIR` (or
`HARBORRAG_PROJECT`); without either, the CLI walks up from the current directory to the
nearest `harborrag.yaml` or checkout, whichever is closer. When that is a project
directory other than the current directory and stderr is a terminal, it prints
`harborrag: using project DIR` on stderr. A walked-to directory is only accepted when you
own it and it is not world-writable (the same rule as git's `safe.directory`), so a
marker planted in `/tmp` or another shared ancestor cannot silently reconfigure your run;
`--project` is the explicit opt-in.

In a project directory, settings are read in this order of precedence: shell
environment, then the project `.env`, then `runtime:` in `harborrag.yaml`, then
defaults.

Every key under `runtime:` must be a runtime setting, such as `tenant_id` or
`control_db_url`. The CLI exports these keys as `HARBORRAG_*` variables, so it compares
them without regard to case. Any other key, a typo such as `contol_db_url` included,
stops every command with exit 1 and names it, in a terminal or with `-o table` as this
line, and elsewhere as the error envelope with `internal_error`:

```text
harborrag: /path/to/project/harborrag.yaml: unknown 'runtime' settings: contol_db_url
```

Keys that are not runtime settings, such as `local_source_root`, `log_level`,
`connector_allowed_hosts`, `host`, `port`, `auth_mode` or an `mcp_` key, are refused the
same way; set those in the environment or the project `.env` instead.

## Manage projects and connections

A project groups connections inside a tenant. Create one before you save a connection
in it:

```bash
uv run harborrag projects create engineering --project-name "Engineering"
```

A connection's body file is the same JSON as the HTTP `PUT`, in JSON or YAML:
`source_type`, `name`, `credentials`, `config` and `advanced`. `credentials` and
`config` are required on `create` and `update`, as over HTTP, even when empty. A
Swagger UI template saved to a file works as is. `harborrag source-types list`
describes the fields each source type takes.

```yaml
source_type: jira
name: Jira main
credentials:
  method: api_token
  base_url: https://your-company.atlassian.net
  email: bot@example.com
  api_token: {secret_ref: env:JIRA_TOKEN}
config:
  jql: project = DEMO
advanced:
  page_size: 50
```

```bash
uv run harborrag connections test engineering/jira-main -f jira-main.yaml
uv run harborrag connections create engineering/jira-main -f jira-main.yaml
```

A `local_file` connection has no secrets, so its `credentials` is an empty mapping:

```yaml
source_type: local_file
name: Team docs
credentials: {}
config:
  source_path: /data/sources
```

`connections test -f` is lenient: it treats a missing `credentials` or `config` as
empty, so a body that tests fine can still be refused by `create` with a missing-field
error.

- A secret is a value, or `{secret_ref: env:NAME}`, in the file. `connections create` and
  `connections update` also take `--secret-prompt api_token`: leave the secret out of the
  file and type it without echo. Never put a secret on the command line. A secret left
  out on `update` keeps its stored value.
- An `env:` reference can be set only from the CLI and `config/sources/connectors.yaml`;
  the HTTP API takes values. The worker reads `NAME` from its own environment.
- `update` replaces `config` whole, and `advanced` when the file has it; start an update
  from `harborrag connections get REF -o yaml`.
- `test` checks sign-in, reachability and a sample of items without saving. Without
  `-f` it tests the saved connection. When a check fails it prints `"ok": false` and
  exits 8; a passing test exits 0.
- In local mode `test` runs its checks in the CLI's process, so it checks a `local_file`
  connection's folder on the machine where the CLI runs, as `--inline` reads it. The
  stack's `default/harborrag-workspace` names `/data/sources`, which exists only in the
  containers, so from a checkout it answers `"ok": false` and exits 8 while the same test
  over HTTP passes.
- `delete` removes the connection's documents and stored secrets in the background,
  and prints the job. Without `--purge` the connection is hidden and its source row stays
  as `deleted`; creating the same `connection_id` again revives it. `--purge` also drops
  its ingestion history and the row.
- `list --source-type` takes a source type exactly as the API names it: `jira`,
  `confluence`, `sharepoint`, `local_file` or `github`. A provider alias or another
  spelling, such as `local` or `Jira`, is `422 validation_error`, exit 2.

`projects delete` removes only an empty project: while the project has connections it
fails with `409 in_use`, exit 4, and removes nothing. `--cascade` also removes its
connections, documents and secrets in the background and prints the job. A project
without connections is deleted at once, with or without `--cascade`, and the command
prints nothing in JSON and YAML and `Done.` in a table. A project whose only
connections were deleted without `--purge` purges them first, in the same call; if that
fails the call answers `503` and keeps the project, and running it again finishes the
purge.

The fields, statuses and errors are in [Connections](../connections.md).

## Run and control ingestion

An ingestion run reads one connection's source and indexes what changed. Start one by
the connection's ref:

```bash
uv run harborrag ingestions start default/harborrag-workspace --wait
```

`start` submits the run to Temporal and prints it, as `POST /v1/admin/ingestions`
answers. `--mode force` re-reads and re-processes everything, and `--updated-after` takes
a date-time with a UTC offset, such as `2026-11-01T00:00:00Z`. `--item-refs` answers
`501 not_supported` in 2.0.1. A second start while a run is going fails with
`409 already_running`, exit 4.

An unknown project or connection is `422 reference_not_found`, exit 2, as over HTTP.
`ingestions start` needs the connection to be stored: the CLI does not import
`config/sources/connectors.yaml`, which the API does once at its first start.

### Follow a run

`ingestions start --wait` and `ingestions get INGESTION_ID --watch` read the run every 5
seconds until it ends; they add nothing on the server. In table mode they print one line
whenever the status or a counter changes, the last one when the run ends:

```text
9d9856bb-af05-40ac-af8c-4b946019fdca  succeeded  discovered=39 processed=39 skipped=0 failed=0
```

With `-o json` or `-o yaml` they print only the final run. The command exits 0 when the
run succeeded and 8 when it ended `failed` or `cancelled`. There is no time limit: Ctrl-C
stops following, leaves the run going, prints how to re-attach and exits 130:

```text
Stopped following; the run keeps going. Re-attach with: harborrag ingestions get <ingestion_id> --watch
```

When a read of the run fails while following, for example because Temporal is
unreachable, the command stops following and leaves the run going. It exits with that
error's code, such as 6 for `503`, and the error says how to re-attach; in JSON its
`details` carry the run's `ingestion_id`:

```text
error 503 dependency_unavailable: temporal is unavailable; stopped following, the run started and keeps going. Re-attach with: harborrag ingestions get <ingestion_id> --watch (trace e41dea83…)
```

A run that does not exist is `404 not_found`, exit 3, as without `--watch`.

### Pause, resume, cancel and retry

`ingestions pause`, `resume` and `cancel` apply the same rules as the HTTP API and print
the run. An action the run's status does not allow is `409 invalid_state`, exit 4, and
changes nothing. `resume` works on a paused run, including one paused in the Temporal UI,
and on a queued or running run that holds a pause it has not applied yet, such as one sent
during discovery; it takes that pause back. `ingestions retry-failures` starts a new run of a finished run's failed items;
`failures list` and `failures retry` work across runs. The rules are in
[Start and control ingestions](../connections.md#start-and-control-ingestions).

### Run an ingestion in this process

`ingestions start REF --inline` runs the pipeline in the CLI's process, without Temporal
or a worker, for development. It refuses `--wait`, which it already does, and
`--item-refs`. Like a start through Temporal, it refuses a connection that has a
pending, running or paused run with `409 already_running`, exit 4. It prints the run's
result, `{task_id, status, discovered, published, unchanged, failed, skipped}`, and
exits 0 when `status` is `COMPLETED` or `PARTIAL`, else 8.

`--inline` reads the files on this machine, so a `local_file` connection's `source_path`
must be an existing file or directory here; if it is not, `--inline` refuses the
connection, as shown below. It must also lie inside `HARBORRAG_LOCAL_SOURCE_ROOT` when
the CLI has one, which it needs only to limit the folders it reads. The stack's
connections name the folder as the containers see it: `default/harborrag-workspace`
reads `/data/sources`. On a machine without that directory, `--inline` refuses such a
connection with `422 validation_error` on `config.source_path`, exits 2 and runs
nothing:

```text
error 422 validation_error: connection default/harborrag-workspace cannot run inline; config.source_path: /data/sources is not an existing file or directory on this machine; --inline reads files from here (trace 1a2b3c4d…)
```

## Ask a grounded question

`chat` runs the operation of `POST /v1/chat/completions` with `stream: false` and prints
the answer with its numbered citations; `-o json` prints the completion body.

The CLI takes no key. It reads as the local operator, a reader of the whole tenant the
command acts in. It reads the access database for the
final access check on every passage and to look up the projects you name: with
`HARBORRAG_ENV=dev`, the default, through the control database login, and with
`staging` or `prod` through `HARBORRAG_ACCESS_DB_URL`, which must then be set. Content
indexed before the upgrade to 2.1.0 is found only once `harborrag labels backfill` has
labelled it.

Ask:

```bash
uv run harborrag chat "Explain HarborRAG in one paragraph." -o json
```

Without `--session-id` it asks a one-off question, which stores nothing;
`--project-id` limits a one-off question to a project. `--session-id` continues a
session stored for `DEFAULT_USER`, the user the CLI acts as; a session created over HTTP
belongs to its key's user and answers `404 not_found`, exit 3. `--connection-ref`
narrows the search to a connection, and
`--mode` picks `classic` (the default) or `instant`. `advanced` and `auto` pass
validation but answer `422 mode_unavailable`, exit 2, until v2.1.0.

The routes and the answer's fields are in the [Chat guide](../chat/README.md).

## Check the setup

```bash
uv run harborrag doctor
```

`doctor` runs without the API and checks, one line each:

- the project: a `harborrag.yaml` directory or the repository checkout;
- the optional Python clients the local stack needs;
- the connector, parser and model catalogs and the chunking policy;
- `HARBORRAG_LOCAL_SOURCE_ROOT`, the folder `local_file` connections must stay inside,
  and the URL and credential variables of enabled remote connectors;
- Postgres, Temporal, Qdrant and the graph database, with the same checks as `/readyz`.
  `access` is a line of its own when `HARBORRAG_ACCESS_DB_URL` names another host or port
  than the control database;
- the control plane and the object store, which `/readyz` does not check.

It ends with the tenants that hold data. Trimmed, in a terminal:

```text
│  ✓    connectors catalog      4 enabled: confluence-main, harborrag-workspace, jira-main, sharepoint-main  │
│  ✓    control plane           ready                                                                        │
│  ✓    postgres                ready                                                                        │
│  ✓    temporal                ready                                                                        │
│  ✓    qdrant                  ready                                                                        │
│  ✓    graph                   ready                                                                        │
│  ✓    object store            http://localhost:9000                                                        │
╰────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
Tenants with data: DEFAULT
```

A failed check or a warning prints the hint that fixes it. `doctor` exits 0 when every required
check passes, 6 when only service checks failed, and 1 when a configuration check
failed. A warning never changes the exit code. `-o json` prints
`{"checks", "ready", "summary", "tenants", "diagnostics"}`.

What to expect from a checkout:

- `doctor` walks up from the current directory to the checkout, so run it from any
  folder inside the repository. The `project` line reads `repository checkout DIR`.
- The `source path` line reads `HARBORRAG_LOCAL_SOURCE_ROOT` the way `local_file`
  connections do. While it is unset the line warns: the CLI and `connectors.yaml` accept
  any path, but the API refuses every `local_file` connection until the variable is set.
  That is fine on the host of the Compose stack, which sets the variable for the API and
  the workers. When it names a directory that does not exist on this machine, for example
  `/data/sources`, which only the containers have, the line also warns, and the CLI
  refuses connections to folders on this machine. Unset it for the CLI.
- The `control db` line warns, `using the local sqlite fallback, not the stack's Postgres`,
  while `HARBORRAG_CONTROL_DB_URL` is unset in a checkout; writes refuse that database, as
  [above](#run-from-a-repository-checkout) describes.
- The `connector credentials` line warns, and names the connectors, while an enabled
  remote connector has blank variables. Its hint lists the blank variable names per
  connector, never their values. The shipped catalog enables three, so a fresh
  checkout warns until you fill in `env/.env.connector` or set `enabled: false` on the
  connectors you do not use in `config/sources/connectors.yaml`. It does not fail
  `doctor`.
- A `removed settings` line appears, as a warning, while `env/.env.api`, `env/.env.mcp`
  or `env/.env.temporal` still gives a value to a shared-tenant setting that 2.1.0
  removed, `env/.env.api` to `HARBORRAG_AUTH_MODE` or `HARBORRAG_AUTH_SECRET`, or
  `env/.env.mcp` to `HARBORRAG_MCP_READER_TENANT_ID` or to a `HARBORRAG_MCP_KEY_STORE`
  other than `postgres`. It names the file and the setting, never the value, and it also
  names a file it could not read. Delete the lines before you start the stack, because the
  service that reads them can refuse to start; see
  [Remove the shared-tenant settings](../upgrading/2.1.0.md#9-remove-the-shared-tenant-settings).
- A `renamed settings` line appears, as a warning, while `env/.env.database` still gives a
  value to one of the `MINIO_*` variables that 2.1.0 renamed. It names each variable with
  its new name, never the value; see
  [Move the Compose stack to RustFS](../upgrading/2.1.0.md#move-the-compose-stack-to-rustfs).
- A `wildcard tenant` line appears, as a warning, while the control database holds a
  project, a connection, a settings revision or an ingestion in tenant `*`, which 2.1.0
  gives to no tenant. It counts the rows in each table; see
  [Remove rows in the wildcard tenant](../upgrading/2.1.0.md#10-remove-rows-in-the-wildcard-tenant).
- An `unreadable rows` line appears, as a warning, while a project or a connection of any
  other tenant fails validation. Listings leave such a row out, so its own tenant does not
  see it. The line counts the rows in each table. `doctor` also logs a warning with
  `fails validation` and the row's ID for each of them, on standard error.
- A `hidden rows` line appears instead of these two, as a warning, when the rows could not
  be counted.
- `doctor` opens the control database as the API does, so it applies any pending
  migration. Do not point it at the database of an older release before you upgrade.

## Read and change runtime settings

`settings schema`, `settings get` and `settings set` call the settings routes. A level is
`tenant` (the default), `project:PROJECT_ID` or `connection:PROJECT_ID/CONNECTION_ID`.

```bash
uv run harborrag settings get --effective
```

`settings set KEY=VALUE …` reads a value as JSON when it parses, such as `8`, `true`,
`null` or `"liteparse"`, and as a string otherwise. `KEY=null` removes the override at
that level, `--dry-run` shows the change without saving it, and `-f FILE` takes the
changes as a JSON or YAML object:

```bash
uv run harborrag settings set retrieval.top_k=8 --level project:engineering
```

The keys and levels are in [Runtime settings](../configuration/runtime-settings.md).

### Import and export a settings file

```bash
uv run harborrag settings export --level tenant --file settings.yaml
uv run harborrag settings import settings.yaml
uv run harborrag settings import settings.yaml --apply
```

`settings export` writes registry keys only, to stdout or to `--file PATH`, in the shape
`import` reads, and leaves out overrides of a deleted project or connection, naming each
on stderr. Without `--level` it writes every level.

`settings import` prints what the file would change. For a file that sets
`retrieval.top_k: 8`, with `-o yaml`:

```yaml
applied: false
revision: null
changes:
- level: tenant
  key: retrieval.top_k
  from: 5
  to: 8
  applies: live
skipped: []
dry_run: true
```

With `--apply` it writes the changes as one revision whose source is `import`; into a
tenant with no data it asks first, as any write does, so a script passes `--yes`.
Boot-only keys are reported and skipped. `--prune` also removes stored overrides the
file lacks, at any level. An invalid file exits 2, naming the file and the key, and
applies nothing.

<a name="manage-mcp-reader-keys" id="manage-mcp-reader-keys"></a>

## Manage HarborRAG keys

```bash
uv run harborrag auth bootstrap-admin --tenant DEFAULT --email admin.user@example.com --name "Admin User" --expires-in 7d
uv run harborrag auth bootstrap-admin --reissue --tenant DEFAULT --email admin.user@example.com --expires-in 7d --key-name admin-2
uv run harborrag auth keys list --tenant DEFAULT
uv run harborrag auth keys revoke --reason "laptop replaced" --key-id KEY_ID
```

- `bootstrap-admin` creates a tenant's first admin, for an explicit `--tenant`: a user,
  an admin group with an admin grant on the whole tenant, and the user's hashed,
  tenant-bound key with a lifetime such as `7d` or `12h`. The secret goes only to a new
  file, `~/.harborrag/keys/admin.key` unless `--key-name` or `--secret-output` names
  another, never to the terminal. `--migrate` applies pending control-database
  migrations. A second bootstrap of the same tenant is refused while any group holds an
  admin grant on the whole tenant.
- `bootstrap-admin --reissue` gives an existing admin a new personal key, when the old
  one expired, was revoked or was lost. It revokes no key. The user named by `--email` must be in a
  group with an admin grant on the whole tenant; nothing else is created. `--name` and
  `--group-name` are refused with it, and an email that names no such admin exits 3.
  Pass a new `--key-name` or `--secret-output`, because the first key's file usually
  still exists.
- `list` shows a tenant's keys with their state and owner, never hashes or secrets.
- `revoke` revokes one key by ID, or with `--tenant` and `--owner` every active key of
  one owner in a tenant. The owner is `user:<user_id>`, `group:<group_id>`, or the old
  owner of a key moved from an earlier release, such as `user-alex`. The reason is
  recorded on the key, and the audit log records who revoked it. The HTTP API may accept
  the key for up to `HARBORRAG_ACCESS_CACHE_TTL_SECONDS` more, 60 by default; restart it
  to cut the key off at once.

`bootstrap-admin` and `auth keys` take the global options and print like the other
commands. A command prints the object itself, such as `{"key_id": …, "environment": …,
"secret_written_to": …}` for `bootstrap-admin` and `{"keys": […]}` for `list`, in
`-o table`, `json` or `yaml`. A failure is the common
[error envelope](#read-errors-and-exit-codes) with its exit code:

| Exit code | Meaning |
| --- | --- |
| `1` | The management DSN file is missing, unreadable, not a regular file, not UTF-8, empty or readable by other users; the secret file could not be written; the outcome of `bootstrap-admin` is unknown, and the message says how to check the key; or a migration that `--migrate` ran failed for a reason that `6` does not name. The message is then only `Internal server error`; start the API once to find the reason in its log |
| `2` | An option is missing or refused, such as a lifetime over the limit, an invalid email or a malformed tenant ID, or the secret file already exists. `bootstrap-admin` checks every option before it migrates or writes anything |
| `3` | The key or the admin does not exist |
| `4` | The tenant already has an admin, or its email or group name is taken |
| `6` | The key table is missing or behind, a database role or privilege stopped a migration that `--migrate` ran, or the database is unreachable or refuses the write. `bootstrap-admin` then created nothing and removed the secret file. When a role or privilege stopped a migration, the message says why and what to do first |

`list` defaults `--tenant` like the resource commands. See [Global options](#global-options).
`bootstrap-admin` requires an explicit `--tenant` so a forgotten tenant cannot mint a live
key in the default tenant. Use 1 to 128 ASCII letters, digits, `.`, `_` or `-`, starting
with a letter or digit. This excludes whitespace, invisible and control characters, and
`*`. A well-formed but mistyped tenant ID still creates a new tenant, so check it before
you run the command. `--secret-output -` is refused because the secret goes only to a file.

`revoke` needs `--key-id` alone, or `--owner` together with an explicit `--tenant`.
When revoking an owner's keys, a missing or empty `--tenant` exits with code 2 before
any key is revoked.

A key works only on servers with the `HARBORRAG_ENV` it was issued in. `bootstrap-admin`
prints that environment, and warns when the variable is not set and the key is for `dev`.

`bootstrap-admin` and `auth keys` read the control database DSN from the file that
`HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE` names, so the DSN never appears in argv or shell
history. The file must be readable only by you (mode `0600`), and its DSN wins over
`HARBORRAG_CONTROL_DB_URL` and `env/.env.database`. Each command refuses to start
without it, before it touches the filesystem. The operator notices of these commands
print on stderr only when the command succeeds, so a failure's stderr is the error
envelope alone. The exception is the warning that the DSN names a local SQLite database,
which prints at once so a failure on the wrong database carries its hint.

The development command [`acl canary-reset`](commands.md#harborrag-acl-canary-reset)
also requires this file. Its DSN must point to the same database as
`HARBORRAG_CONTROL_DB_URL` and, when set, `HARBORRAG_ACCESS_DB_URL`.

Lifetime limits, the key format and how the MCP server checks keys are in
[How HarborRAG keys work](../detailed-guides/mcp-server/server-operations.md#how-harborrag-keys-work).
