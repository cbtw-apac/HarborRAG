# Troubleshooting

Find the symptom you see, its likely cause, and the fix. Commands are written as you run
them from inside a clone of the repository, with `uv run harborrag …`.

## Start with `harborrag doctor`

`doctor` checks the setup one line at a time: the project, the Python clients, the
connector, parser and model catalogs, the local source root, the credential variables of
remote connectors, and the local services, Temporal included. It ends with the tenants
that hold data.

```bash
uv run harborrag doctor
```

Each ✗ line names the problem, and the hint under it names the `env/.env.*` file or the
`scripts/deployment/dev.sh` command that fixes it. `doctor` exits 1 while a required
configuration check fails, and 6 when only service checks fail; a warning does not count.
Like the other commands, it walks up from the current directory to the clone, so you can
run it from any folder inside. The
[CLI reference](../cli-reference/README.md#check-the-setup) lists every check.

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| The CLI refuses a `local_file` connection with `config.source_path: must be inside …` | The CLI has a `HARBORRAG_LOCAL_SOURCE_ROOT` that does not hold the folder. The `env/.env.database` template of 2.0.0 set it to `/data/sources`, which only the containers have | Delete the `HARBORRAG_LOCAL_SOURCE_ROOT` line from `env/.env.database`, or unset the variable if you exported it. Compose still sets it for the API and the workers |
| An ingestion of a `local_file` connection fails at once, and the worker log and the Temporal UI show `discover_connectorconfigurationerror` | `source_path` is relative or names a folder the worker does not have. The CLI saves such a path, and the worker accepts only absolute paths inside its own `HARBORRAG_LOCAL_SOURCE_ROOT` | Set `source_path` to the folder as the worker sees it, such as `/data/sources`. In the Compose stack that is the folder `LOCAL_SOURCE_PATH` names in `env/.env.connector` |
| `source path` warns that `HARBORRAG_LOCAL_SOURCE_ROOT` does not name a directory on this host | The value is a container path such as `/data/sources`, which only the API and workers have | Unset the variable for the CLI, as in the row above |
| `source path` warns that `HARBORRAG_LOCAL_SOURCE_ROOT` is unset | The CLI accepts any `local_file` path, but the API refuses every `local_file` connection while its own root is unset | Nothing to fix with the Compose stack, which sets it for the API and the workers. Otherwise set it in their environment |
| `connections test` on a `local_file` connection reports `"ok": false` and exits 8 | The test looks for the folder on this machine, and `/data/sources` exists only in the containers | Expected for the stack's connections. Start an ingestion to check them |
| `connector credentials` warns `blank credentials for: …` | An enabled remote connector (Jira, Confluence or SharePoint) has blank URL or credential variables | Nothing to fix if you do not use them. Otherwise fill them in `env/.env.connector`, or set `enabled: false` on the connectors you do not use in `config/sources/connectors.yaml` |
| `removed settings` warns that an env file `still sets HARBORRAG_…` | A line from a 2.0.x template is still in `env/.env.api`, `env/.env.mcp` or `env/.env.temporal`, and the service that reads it can refuse to start | Delete the line; see [Before you upgrade](../upgrading/2.1.0.md#1-before-you-upgrade) for the sign-in and MCP settings, and [Remove the shared-tenant settings](../upgrading/2.1.0.md#9-remove-the-shared-tenant-settings) |

## Report a problem

Include the output of `harborrag --version`, `harborrag doctor` and the commit of your
clone in a bug report. The version names the release line and works even when the project
directory or the services are broken; a checkout of `main` prints the same version as the
release, so the commit tells us which code you run.

```bash
uv run harborrag --version
git rev-parse --short HEAD
```

## Installation and imports

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `ModuleNotFoundError: harborrag_*` | The command ran outside the clone's environment, or the environment is out of date | Run `uv sync --all-packages --extra dev` in the clone, then run commands through `uv run` or activate `.venv` |
| `uv` cannot create a cache or lock file | The global uv cache is not writable | Point `UV_CACHE_DIR` at a writable directory; see the [uv cache documentation](https://docs.astral.sh/uv/concepts/cache/) |
| An optional parser or provider import fails | The package extra or the native runtime that backend needs is missing | Install the matching `harborrag-adapters[...]` extra and the backend's prerequisites; see [Installation](../../getting-started/installation.md#add-parser-and-pdf-extras) |

## Configuration

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| The connector catalog example fails to load | The path was copied without the `.example` suffix | Load `config/sources/connectors.example.yaml`; see [Load and build](../configuration/connector-config.md#load-and-build) |
| `Connector 'harborrag-workspace' requires environment variable 'LOCAL_SOURCE_PATH' for 'source_path'` | The example maps `source_path` to that variable | Export it, or pass `environment=` or `overrides=` to `catalog.build` |
| The `models catalog` check of `harborrag doctor` fails with `environment variable <VARIABLE> is not set` or `<VARIABLE> is blank` | `config/models/models.yaml` expands every `${VARIABLE}` when it loads, and `doctor` also refuses one that is set but blank | Set each variable the catalog reads to a value in `env/.env.models`, which the CLI reads itself; see [Check a catalog before you use it](../configuration/model-config.md#check-a-catalog-before-you-use-it) |
| `model configuration has unknown top-level key(s): …` | The model catalog holds a section other than `chat`, `embed` and `rerank`, such as a misspelled one or the removed `profiles:` | Fix the spelling or remove the section; see [What the catalog refuses](../configuration/model-config.md#what-the-catalog-refuses) |
| A log or an error says `deployment '…' has an empty api_key; set the variable it reads` | The key variable of that model deployment is set but blank or only whitespace. HarborRAG refuses it when it builds the model's client, instead of letting LiteLLM send another key | Fill the variable in `env/.env.models`, or in the deployment's secret manager, and recreate the API, worker and MCP server containers |
| A model server answers `401` for a deployment that has no `api_key` in a catalog of your own | The deployment sends the placeholder `harborrag-no-api-key` instead of an environment key such as `OPENAI_API_KEY`, which LiteLLM sent in earlier releases | Give the deployment the key it needs, such as `api_key: ${OPENAI_API_KEY}`, and recreate the API, worker and MCP server containers; see [What the catalog refuses](../configuration/model-config.md#what-the-catalog-refuses) |
| The MCP server stops at startup, or the API fails search and chat, with `HARBORRAG_RERANKER_API_KEY is empty, and the rerank model needs it`; the `models catalog` check of `harborrag doctor` fails with the same message | `HARBORRAG_RERANKER_MODEL` is set and the reranker key is blank. The shipped rerank deployment reads its key from that variable, and a key read from a blank variable is refused for every provider, even for a gateway that takes rerank calls without one | Set `HARBORRAG_RERANKER_API_KEY` in `env/.env.models`, or unset `HARBORRAG_RERANKER_MODEL` to turn reranking off, then recreate the API, worker and MCP server containers |
| `PATCH /v1/admin/settings` refuses `retrieval.rerank: true` with `422 validation_error` | The model catalog names no rerank model, as the shipped one does not until `HARBORRAG_RERANKER_MODEL` is set, or the API started before it was. A blank `HARBORRAG_RERANKER_API_KEY` has the same effect | Set `HARBORRAG_RERANKER_MODEL` and `HARBORRAG_RERANKER_API_KEY` in `env/.env.models` and run `scripts/deployment/dev.sh api`; see [Rerank chat retrieval](../configuration/runtime-settings.md#rerank-chat-retrieval) |
| The API, the worker, the MCP server or the CLI stops at startup with `HARBORRAG_QDRANT_URL names a port other than 6333, but gRPC would still dial port 6334 on that host` | `HARBORRAG_QDRANT_URL` names another REST port, such as a mapped `16333`, while gRPC is preferred and `HARBORRAG_QDRANT_GRPC_PORT` is unset, so gRPC would reach port 6334, which can belong to another Qdrant | Wherever `HARBORRAG_QDRANT_URL` is set, set `HARBORRAG_QDRANT_GRPC_PORT` to the gRPC port of the same Qdrant, or `HARBORRAG_QDRANT_PREFER_GRPC=false`. For the Compose API and worker, that is `env/.env.temporal`; see [Ingestion runtime environment](../configuration/config-file-reference.md#ingestion-runtime-environment) |
| `Enabled parser definitions '…' and '…' both configure family 'pdf'` | More than one enabled definition replaces the same parser | Enable only one definition per parser family |
| The API or the worker stops at startup with `unsupported pdf backend 'liteparse'`, or another removed parser engine or setting | `config/ingestion/parsers.yaml` was written for an earlier release | Start again from the shipped file; see [Parser changes](../upgrading/2.1.0.md#11-parser-changes) |
| Unknown fields are rejected | Configuration models use strict validation | Fix the spelling, or move Python-only callbacks into code overrides |

Example files (`*.example`, `*.example.yaml`) are not loaded automatically: nothing reads
them unless you name them. From a clone, the CLI reads the `env/` files listed in
[Run from a repository checkout](../cli-reference/README.md#run-from-a-repository-checkout),
and the services get theirs from Docker Compose. Anything else reads only the process
environment: your shell, a container runtime or a secret manager.

## Ingestion and Temporal

An ingestion is one run that reads a connection's source and indexes its documents. A
connection is one configured data source, stored in the control database (the HarborRAG
Postgres database).

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `harborrag` is not found | The console script is not on your `PATH` | Run `uv run harborrag` from the clone |
| `harborrag: no project found. Run it inside a HarborRAG repository checkout, or pass --project DIR for a directory containing harborrag.yaml.` in a terminal or with `-o table`, or the error envelope with `internal_error` and that message elsewhere, with exit 1 | The command ran outside a clone of the repository | `cd` into the clone, or any folder inside it, and run the command again; see [Run from a repository checkout](../cli-reference/README.md#run-from-a-repository-checkout) |
| `Refusing to ingest or change connections from a repo checkout in the local sqlite control DB` | The CLI in a clone uses a local SQLite file until you point it at the stack's Postgres; `doctor` warns `using the local sqlite fallback` | Uncomment the `HARBORRAG_CONTROL_DB_URL` line in `env/.env.database`, or export it together with `HARBORRAG_SECRETS_ENCRYPTION_KEY`; see [Run from a repository checkout](../cli-reference/README.md#run-from-a-repository-checkout) |
| `Invalid value for REF: expected PROJECT_ID/CONNECTION_ID` | The command was given a bare key such as `harborrag-workspace`, or a source type such as `local` | Pass the connection's ref, such as `default/harborrag-workspace`; `uv run harborrag connections list` lists them |
| `ingestions start` fails with `422 reference_not_found` | The project or the connection does not exist in the tenant; an imported connection exists only in the tenant `HARBORRAG_TENANT_ID` named at the first start, `DEFAULT` unless set | Check the ref and `--tenant` with `uv run harborrag connections list`; see [Run and control ingestion](../cli-reference/README.md#run-and-control-ingestion) |
| `ingestions start` fails with `422 source_mapping_invalid` and `details.gap` `project_missing` | The connection's project does not exist | Create the project, or move the connection to an existing one; see [Read, change and delete connections](../connections.md#read-change-and-delete-connections) |
| `ingestions start` fails with `422 source_mapping_invalid` and `details.gap` `project_in_other_tenant` | The connection's project belongs to another tenant | Check `--tenant`, then fix the connection's project |
| `ingestions start` fails with `422 source_mapping_invalid` and `details.gap` `source_missing` | The connection has no source record, for example because it is being deleted | Check the ref with `uv run harborrag connections list`; import or create the connection again if it is gone |
| `ingestions start` fails with `422 source_mapping_invalid` and `details.gap` `changed_since_submission` | The connection's project or source changed after the run was submitted | Start the ingestion again |
| A run or a scheduled firing fails with `source_mapping_invalid` | The connection no longer maps to a project and source of its tenant; none of these heal on retry, so the firing is not retried | Fix the connection as in the four rows above, then start a new ingestion; the next firing picks the fix up |
| `connections get` fails with `404 not_found` and exit 3 | No connection has that ref in the tenant | Check the ref and `--tenant` with `uv run harborrag connections list` |
| An old subcommand such as `harborrag source list` exits 2 with `was renamed` | The command was renamed in 2.0.0 | Run the command the message names; see [Upgrading](../upgrading/2.0.0.md#update-scripts-for-cli-v200) |
| `ingestions start` fails with `Tenant … has no data yet; pass --yes to create it` | The write goes to a tenant that holds no data, without a terminal to ask | Check `--tenant`, `HARBORRAG_TENANT_ID` and the CLI profile for a typo; pass `--yes` only to create the tenant |
| An ingestion command cannot connect to Temporal | `HARBORRAG_TEMPORAL_TARGET` does not name a reachable Temporal frontend | Set it, normally to `localhost:7233` from the host; `ingestions start --inline` needs no Temporal |
| Temporal starts but no HarborRAG worker appears | The worker was not started | Run `scripts/deployment/dev.sh worker` |
| PDFs and images wait for a long time, then fail with `page_reader_down` | The [page reader](../configuration/parser-config.md#page-reader) does not answer, or is too busy | Check it with `docker ps --all --filter name=page-reader` and `curl http://127.0.0.1:8090/health`, start it with `scripts/deployment/dev.sh worker`, then sync again |
| PDFs and images fail with `parser_unavailable` | `HARBORRAG_PAGE_READER_URL` is blank, leads to something else, or leads to a reader of another version than `reader` in `config/ingestion/parsers.yaml` | Fix the address, or make `reader` name the version that runs, and restart the API and the worker |
| The Temporal worker exits at startup | A configuration path, a model credential or a store endpoint is wrong | Check the connector, parser and model configuration paths, the model credentials, and the Qdrant and FalkorDB endpoints |
| `HARBORRAG_SECRETS_ENCRYPTION_KEY or HARBORRAG_SECRETS_ENCRYPTION_KEY_FILE must be set when HARBORRAG_CONTROL_DB_URL is not SQLite` | The process has no key to encrypt and read stored connection secrets | Give the API and every worker the same key; `scripts/deployment/dev.sh bootstrap` generates one, or generate it by hand with `openssl rand -hex 32` |
| `dev.sh` stops with `HARBORRAG_SECRETS_ENCRYPTION_KEY is blank in env/.env.database, but … already holds a database` | A database already exists and may hold secrets written with an earlier key, so `dev.sh` will not generate a new one | Restore the key the database was written with |
| `secret ref cannot be decrypted` | The key changed after the secrets were stored | Restore the earlier key, or enter the connection's secrets again; see [Secrets](../connections.md#secrets) |

### An accepted ingestion appears to do nothing

A `202 Accepted` answer means the ingestion workflow was submitted; processing continues
in the background. Read the ingestion first:

```bash
curl --fail-with-body \
  --header "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8000/v1/admin/ingestions/INGESTION_ID
```

`$TOKEN` is a HarborRAG key with the `ingestor` role or higher; the local stack needs one
too. The first key comes from `harborrag auth bootstrap-admin`; see
[Connections](../connections.md#before-you-start). From the
CLI, `uv run harborrag ingestions get INGESTION_ID` reads the same run.

`counters.discovered` above 0 with `counters.processed` at 0 can mean the first bounded
batch of documents is still running; it does not mean the worker is idle. Follow the
worker logs and look for the same ingestion ID, logged as `task_id`, with its
`workflow_id`, stage and safe error code:

```bash
docker logs --follow harborrag-temporal-temporal-worker-1
```

See [`docker logs`](https://docs.docker.com/reference/cli/docker/container/logs/) for its
options. At `HARBORRAG_LOG_LEVEL=INFO`, HarborRAG logs API submissions, source discovery,
document outcomes, safe activity failures and finalization. `DEBUG` also logs each
activity's start, completion and duration. Every record names the logger, Python module,
function and source line. Logs never contain connector credentials, document content,
prompts or model output.

If the worker reports that earlier chunk or representation artifacts are missing during
a metadata-only update, current releases fall back to fresh encoding; this reuse is an
optimization and must not fail the ingestion. For a run an older worker created, let it
finish, deploy the current worker, and retry its retryable document failures with
`POST /v1/admin/ingestions/{ingestion_id}/retry-failures`. If the retry answers
`409 invalid_state` because the processing configuration changed, start a new ingestion of
the connection instead.

### A stopped ingestion still answers `409 already_running`

Stop an ingestion with `POST /v1/admin/ingestions/{ingestion_id}/cancel` or
`uv run harborrag ingestions cancel INGESTION_ID`, not with Terminate in the Temporal
UI. A terminated workflow never records its end, so the run stays `running`.

Before HarborRAG refuses a start, it asks Temporal about the running ingestion. A run
whose workflow ended is recorded as `cancelled` (terminated or cancelled) or `failed`
(failed, timed out, or completed without recording its end), and the start goes ahead.
Removing the connection or cancelling the run does the same; until one of these
happens, the run still reads `running`. A run that Temporal reports as running or
paused, or cannot describe, still blocks its connection. The `409` names the blocking
run in `details.ingestion_id`, also for `ingestions start --inline`. It is `null` when
another start of the same connection is still registering its run.

A run whose workflow Temporal no longer has, for example after its history passed the
namespace retention, stays `running` until you cancel it. Cancelling a running or paused
run records it as `cancelled` with `error_category` `workflow_not_found`.

### A connection removal stays `deleting`

A delete answers `202` and removes the connection in the background. Each removal pass
removes the connection's schedules and retires its documents, then runs every pending or
failed cleanup of their versions, including versions that a stopped ingestion indexed but
never published. A cleanup deletes one version's points from Qdrant and its records from
the graph store. While a cleanup keeps failing or another worker still holds it, each
pass stops before deleting the connection's graph records, Postgres history and stored
secrets. The connection stays `deleting`, and searches no longer return its documents.

A pass also stops, with `error_type` `HarborAlreadyRunningError` in its log, while an
ingestion that started just before the delete is still active. The removal goes on once
that ingestion ends.

A project delete purges each of the project's connections the same way, so it waits on
the same cleanup. While an access grant names the project or one of its sources, the
delete answers `409 in_use` with the grants in `details.grant_ids`, and `cascade=true`
does not change that; revoke them first, as described in
[Administer access](../access-administration.md). Otherwise, what
`DELETE /v1/admin/projects/{project_id}` does depends on the connections the project
still has:

- If every one was deleted without `purge=true`, it purges them inside the request, with
  or without `cascade=true`, and starts no background job. While a cleanup of one of them
  keeps failing, it answers `503 dependency_unavailable` with
  `a connection of the project could not be removed or was added; try again`, and the project
  stays. `uv run harborrag projects delete PROJECT_ID` exits 6 with the same message.
- If any other connection is left, one still `deleting` included, it needs
  `cascade=true` and otherwise answers `409 in_use`. With `cascade=true` it starts a
  background job that purges every connection of the project. The connections whose
  cleanups succeed are purged. A connection whose cleanup keeps failing stays, as
  `deleting`, or as `deleted` if it was deleted without `purge=true`, and the project
  stays with it.

Find the cleanup that blocks the removal. This command lists the tenant's connections
still being removed:

```bash
uv run harborrag connections list --status deleting --tenant TENANT_ID
```

Once a removal without `purge=true` has finished, the connection has the status
`deleted`, and no read or list shows it. Each failed pass logs
`control_plane.connection_removal_failed` with the `job_id`, the `connection_id` and
`error_type` `ConnectionRemovalIncompleteError`. The cleanup logs
`Projection cleanup failed` with its `cleanup_id`, its `document_version_id` and the
`error_type` of the cause. To read the cleanups that block removals in a project, run
this in the control database, for example with `psql`:

```sql
SELECT s.connection_id, s.status AS connection_status,
       s.status_detail ->> 'purge' AS purge,
       j.cleanup_job_id, j.document_version_id, j.status, j.attempt_count,
       j.last_error_code, j.updated_at
FROM sources AS s
JOIN documents AS d
  ON d.tenant_id = s.tenant_id AND d.connection_id = s.source_key
JOIN projection_cleanup_jobs AS j ON j.document_id = d.document_id
WHERE s.tenant_id = 'TENANT_ID'
  AND s.project_id = 'PROJECT_ID'
  AND s.status IN ('deleting', 'deleted')
  AND j.status IN ('PENDING', 'RUNNING', 'FAILED')
ORDER BY s.connection_id, j.updated_at;
```

Each row is a cleanup that the removal of `connection_id` waits for. Another worker
owns a `RUNNING` job. Wait for it to finish. If that worker crashed, the next pass takes
the job over once its `updated_at` is an hour old. A failed job remains available for retry
because the removal keeps its document and manifest. For a `FAILED` job, each attempt
increases `attempt_count` and sets `last_error_code` to
`projection_cleanup_` followed by the cause's class name in lower case. `purge` is `true`
or `false` as the delete that started the removal asked, and empty for a connection that
is already `deleted`.

A cleanup deletes the version's points and graph records, so the usual cause is a store
that is down or timing out; `uv run harborrag doctor` checks each one. Once the store is
back, an API process retries every connection still `deleting`, and every project delete
that runs as a background job, when it starts and then every 60 seconds. A project
delete that answered `503` runs again only when you send it again.

To retry a connection's removal at once, send the same delete again:

```bash
uv run harborrag connections delete PROJECT_ID/CONNECTION_ID --tenant TENANT_ID
```

Use the original purge setting shown in the `purge` column. Include `--purge` for
`true` and omit it for `false`. A matching retry reuses the job ID. Changing the setting
returns `409 invalid_state`. A purge permanently deletes the connection's Postgres
history. A connection that is already
`deleted` cannot be deleted again on its own, because it answers `404`. Its project's
delete purges it, so send that delete again when it purged inside the request.
When the removal has finished, `connections list --status deleting` no longer lists the
connection, and the query above returns no row for it.

As a last resort, cancel a cleanup that cannot succeed. Do this only when the stores are
healthy and the same job still fails, because its state is abnormal, such as a stored
manifest that no longer validates. A cancelled cleanup deletes nothing. The version's
points stay in the tenant's evidence collection in Qdrant, and each one holds a chunk's
text, its document's title and its section path. Searches never return them, because
their document has no active version, but the removed connection's content stays in
Qdrant until you delete those points. So delete them first, then cancel the job:

1. Check with the query above that the job is `FAILED`. A `RUNNING` job belongs to a
   cleanup worker until that worker finishes or the job is an hour old.
2. Read the IDs of the version's points from its manifest, as the body of a Qdrant delete
   request. `psql -At` prints the row alone, without a header, so its output is valid
   JSON. The connection URL is `HARBORRAG_CONTROL_DB_URL` without `+asyncpg`:

   ```bash
   psql "postgresql://USER:PASSWORD@HOST:5432/DATABASE" -At -c "
     SELECT json_build_object('points', manifest -> 'evidence_point_ids')
     FROM projection_manifests
     WHERE document_version_id = 'DOCUMENT_VERSION_ID'" > points.json
   ```

3. Delete those points from the tenant's evidence collection, `PREFIX_TENANT_ID_evidence`.
   `PREFIX` is `HARBORRAG_STORAGE_NAMESPACE_PREFIX`, `harborrag` by default. On the local
   dev stack, Qdrant listens on `http://127.0.0.1:6333`; elsewhere use your
   `HARBORRAG_QDRANT_URL`, and add the header `api-key: <key>` when
   `HARBORRAG_QDRANT_API_KEY` is set:

   ```bash
   curl -X POST "http://127.0.0.1:6333/collections/harborrag_TENANT_ID_evidence/points/delete?wait=true" \
     -H "Content-Type: application/json" --data @points.json
   ```

   The answer holds `"status":"ok"`. A point that is already gone is skipped, so running
   it again is safe.

4. Cancel the job:

   ```sql
   UPDATE projection_cleanup_jobs
   SET status = 'CANCELLED',
       last_error_code = 'cancelled_by_operator',
       completed_at = CURRENT_TIMESTAMP,
       updated_at = CURRENT_TIMESTAMP
   WHERE cleanup_job_id = 'CLEANUP_JOB_ID'
     AND status = 'FAILED';
   ```

   `UPDATE 1` means the job is cancelled. `UPDATE 0` means the job was no longer
   `FAILED`, for example because a removal pass claimed it in the meantime, so check it
   again as in step 1. Keep `last_error_code` in the statement: a removal queues the
   cleanup of a job cancelled without one again.

No removal pass or cleanup runs a cancelled job again. The next removal pass deletes the
connection's graph records, then, with `--purge`, its Postgres history with the cancelled
job and the manifest, then its stored secrets. For a project delete that purges inside
the request, send it again to run that pass.

## Retrieval, chat and MCP

Chat answers over HTTP and the CLI only; the MCP server exposes retrieval tools only.

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| HTTP chat or `uv run harborrag chat` answers that no sources were retrieved, or its answer has no citations although content is ingested | Over HTTP, the key's grants cover none of the content that matches. Over HTTP and in the CLI alike, the content was indexed before the upgrade to 2.1.0 and the labels backfill has not labelled it yet | Check the key's grants with `GET /v1/me`, and have an admin grant its group a role on the project or source; see [Administer access](../access-administration.md). Run `uv run harborrag labels verify --tenant <tenant>`, and the backfill when it reports gaps; see [Label the existing data](../upgrading/2.1.0.md#label-the-existing-data) |
| HTTP chat or `POST /v1/chat/sessions` answers `404 not_found` for a project or connection that exists | The key's grants do not reach it, and the answer is the same as for one that does not exist | Check the key's grants with `GET /v1/me`, and have an admin grant its group a role on the project or on one of its sources |
| Chat fails with `environment variable HARBORRAG_CHAT_API_KEY is not set`, or names another model variable | `config/models/models.yaml` expands the key and the model names before the first call | Fill in `env/.env.models`, or inject the same values through the deployment's secret manager; see [Model configuration](../configuration/model-config.md#the-shipped-catalog) |
| Answers got worse after a change of `HARBORRAG_EMBED_MODEL`, with no error | The stored vectors come from the previous embedding model; both models write 1536 dimensions, so nothing fails | Re-ingest every connection with `uv run harborrag ingestions start PROJECT_ID/CONNECTION_ID --mode force`; see [Model configuration](../configuration/model-config.md#the-shipped-catalog) |
| Every `/v1` call answers `401` | The `Authorization: Bearer <key>` header is missing, or the key is expired or revoked. JWTs and `HARBORRAG_AUTH_MODE=none` no longer exist | Issue a key with `harborrag auth bootstrap-admin` and send it; `harborrag auth keys list` shows each key's state; see [Upgrade from 2.0.1 to 2.1.0](../upgrading/2.1.0.md#5-issue-keys-with-auth-bootstrap-admin) |
| Reading a session's messages returns answers with `content: ""`, no citations and `redacted: true` | The key's access in the tenant changed after those answers were made, a widened grant included, a document they cite was removed, or they were stored before 2.1.0 | Nothing to fix on your side; the questions stay, and asking again answers from what the key may read now. See [Redacted answers](../chat/memory.md#redacted-answers) |
| HTTP chat returns `409 no_indexed_content` | Nothing is published in the connections the turn may read | Ingest a connection of that project first, or check that the key's grants cover a connection with published content; see [Chat](../chat/README.md#handle-errors) |
| HTTP chat returns `503 llm_unavailable` | Model configuration, credentials, provider reachability or a provider limit failed; provider details are not returned to callers | Read the API logs, and check the model catalog with `uv run harborrag doctor`. Its `models catalog` check names a missing or blank variable, but it calls no provider, so a wrong key or an unreachable provider shows only in the API logs |
| The API answers `503 dependency_unavailable` | A store, such as Qdrant, FalkorDB or the S3 object store (RustFS), is down, timing out or too busy to take more requests, or Qdrant, FalkorDB or Postgres refuses HarborRAG's credentials. `details.dependency` names it when known; `graph` is FalkorDB | Start or fix the store, and check its key or password in HarborRAG's configuration; `uv run harborrag doctor` checks each one. Ingestion retries an outage on its own. When Qdrant refuses the key it does not retry: fix the key, then start the run again |
| An MCP client gets JSON-RPC error `-32000` from `/mcp`, or `/api/tools` answers `429` with a `Retry-After` header | The credential sent more than `HARBORRAG_MCP_RATE_LIMIT` requests per second (10 by default), or had more than `HARBORRAG_MCP_MAX_INFLIGHT` requests running at once (4 by default). Both limits count `/mcp` and `/api/tools` together | Retry after the wait, or slow the client down. To raise a limit, set its variable in `env/.env.mcp` and run `scripts/deployment/mcp.sh --http` again; `0` turns that limit off. See [MCP runtime environment](../configuration/config-file-reference.md#mcp-runtime-environment) |
| `harborrag-mcp` exits at startup with `durable MCP audit directory must be owner-only (mode 0700)`, or `durable MCP audit directory must be owned by this process user` | The directory of the durable audit file, `~/.harborrag` unless `HARBORRAG_MCP_AUDIT_PATH` names another, grants access to other users or belongs to another user. An earlier `harborrag auth keys create` or SharePoint sign-in may have created it with a mode such as 0755 | Run `chmod 700` on the directory the message names, as its owner, or set `HARBORRAG_MCP_AUDIT_PATH` to a file in an owner-only directory. HarborRAG never changes the mode of an existing directory |
| `harborrag auth bootstrap-admin` ends with `the outcome of the bootstrap is unknown; key <key_id> may be valid and its secret is in <file>`, or a later run refuses with `<file> already exists; remove it if a bootstrap that never completed left it` | The connection to the control database was lost while the key was being saved, or the command was interrupted, after the key's secret file was written. The CLI cannot tell whether the key was committed, so it keeps the file rather than lose a valid admin key | Run `uv run harborrag auth keys list --tenant <tenant_id>` and look for the key ID, the part of the file's key between `_v1_` and the dot. If it is listed, the file holds that key's secret: keep it, and pass a new `--key-name` or `--secret-output` to any later run. If it is not listed, the commit may still be finishing: keep the file, run the same command again with a new `--secret-output`, and delete the first file only if that run succeeds. If that run exits with code 4, the first key is valid after all; see [Issue, list and revoke HarborRAG keys](../detailed-guides/mcp-server/server-operations.md#issue-list-and-revoke-harborrag-keys) |
| `harborrag auth bootstrap-admin` ends with `the control database failed before the key was saved; nothing was created` and exit code 6 | The management login may not write to the access tables, the database is read-only or down, or another change of the same tenant held its row longer than the 2-second lock wait | Nothing was created and the secret file was removed. Set `HARBORRAG_LOG_LEVEL=DEBUG` and run the command again to see the database's own error, then fix the login or the database |
| A 2.0.1 `harborrag auth keys` command fails with `MCP key store is unavailable` after the upgrade | Migration `0055` moved the keys, and the database refuses changes to the old table | Run the command from 2.1.0. The key is not revoked yet |
| MCP appears to do nothing when started in a terminal | The stdio MCP server waits for a client over pipes and has no port or prompt | Run `scripts/deployment/mcp.sh --check`, or start it with `--http` and open `http://127.0.0.1:8010/` |
| `mcp.sh --http` prints `HarborRAG MCP preflight failed` and starts nothing | A setting or backend the server needs at start-up is missing or unreachable. The line names it, and a `Note:` line above it lists model variables that no env file sets | Fix what the line names and run the command again; see [Checks before the HTTP server starts](../detailed-guides/mcp-server/server-operations.md#checks-before-the-http-server-starts) |
| The MCP preflight line ends in `(cause: InvalidPasswordError)` or `(cause: InvalidAuthorizationSpecificationError)` | Postgres refused the server's read-only role, `harborrag_mcp`: its password is wrong or missing, or the role cannot log in yet, for example on a new database volume, when the stack was not started with `dev.sh up` or the step warned at its end | Run `scripts/deployment/dev.sh mcp-access`, then start the server again; see [Read-only database and object-store accounts](../detailed-guides/mcp-server/server-operations.md#read-only-database-and-object-store-accounts) |
| The MCP server stops at start-up with `HarborConfigurationError: Postgres login harborrag_mcp reaches ... tables, databases or schemas beyond its read-only MCP allow-list` | The API of this release has not migrated the database yet, so the role keeps the grants of an older release, or someone gave it another table, a write privilege (listed as `write <table>`), a role that has either, or CREATE on the database or a schema | Start the API of the same release, for example with `scripts/deployment/dev.sh api --build`, so it applies the migrations, then start the server again. A grant someone added by hand must be revoked; see [Checks before the HTTP server starts](../detailed-guides/mcp-server/server-operations.md#checks-before-the-http-server-starts) |
| The same error names another login than `harborrag_mcp` and says to `point HARBORRAG_CONTROL_DB_URL at the harborrag_mcp login` | `HARBORRAG_ENV` is `staging` or `prod`, and `HARBORRAG_CONTROL_DB_URL` signs in as a login that can write or read more than the MCP server needs, such as the database owner | Give the MCP server the URL of `harborrag_mcp`; see [Read-only database and object-store accounts](../detailed-guides/mcp-server/server-operations.md#read-only-database-and-object-store-accounts) |
| Every `mcp.sh` or `mcp-ui.sh` command, `down` included, stops with `required variable POSTGRES_MCP_PASSWORD is missing a value: run scripts/deployment/dev.sh mcp-access to set POSTGRES_MCP_PASSWORD`, or the same for `POSTGRES_SEARCH_PASSWORD` or `RUSTFS_MCP_PASSWORD` | `env/.env.database` has no password for the MCP server's read-only accounts, as in a file older than these accounts | Run `scripts/deployment/dev.sh up` (or `scripts/deployment/dev.sh mcp-access` once the stack is up), or `scripts/deployment/dev.sh bootstrap` to only write the passwords |
| The MCP HTTP server answers `421 Misdirected Request` or `403 Forbidden Origin` | The request is addressed to a host name other than `127.0.0.1`, `localhost` or `::1`, for example through a reverse proxy, or it comes from a page on another origin | Call the server by a loopback name, or list the proxy's host name in `HARBORRAG_MCP_ALLOWED_HOSTS`, with `HARBORRAG_MCP_AUTH_MODE=api_key`, and restart it |
| The status page disables **Save**, or `PUT /api/config` answers `409` | The container mounts `config/` read-only | Edit `config/mcp/server.yaml` in the checkout and select **Reload YAML** |
| A tool run on the status page answers `tool execution failed (<ErrorType>)` | The tool failed inside the server. The page receives only the error type, as an MCP client does | The server log names the tool, the error type and where it was raised, without the error's message: `scripts/deployment/mcp.sh logs` |
| The browser cannot load or run tools | The credential is missing or wrong, the owner token was used to run a tool, or the HTTP server is not running | Connect with your HarborRAG key to run tools; the owner token from `env/.env.mcp` only edits the configuration. Never paste model API keys into the UI |
| An MCP tool answers `unauthenticated:`, `not_found:` or `unavailable:` | The call has no usable key, names a tenant outside the key's grants, or the server cannot read the permission store | See [Access refusals](../detailed-guides/mcp-server/README.md#access-refusals); run `whoami` to see the key's tenant and grants |
| The stdio MCP server exits at once naming `HARBORRAG_MCP_API_KEY`, `HARBORRAG_MCP_KEY_STORE` or `HARBORRAG_MCP_READER_TENANT_ID` | The client set no HarborRAG key, or the environment still holds a setting of the removed key file or tenant binding | Set the key in the client's server entry, and remove the other two settings; see [Connect an MCP client](../detailed-guides/mcp-server/clients.md#give-the-stdio-server-your-key) |
| A tool change is saved but clients still list the old schema | FastMCP snapshots the advertised schemas at startup | Restart when the UI reports `restart_required=true` |

The MCP configuration UI changes enablement, defaults, numeric limits and tenant overrides
in `config/mcp/server.yaml`. It cannot change provider credentials, provider endpoints or
stored prompt files. See
[Configure tools from the browser](../detailed-guides/mcp-server/server-operations.md#configure-tools-from-the-browser).

## Unexpected logs or oversized embedding input

An error such as `Too many input tokens. Max input tokens: 8192` means the text sent to
the embedding provider exceeded that model's input limit. A character or file-size limit
does not guarantee a safe token count, especially for timestamps, stack traces, escaped
JSON, ANSI sequences and other dense log syntax.

HarborRAG indexes whatever the connection admits; it does not drop timestamped or error-like
text as system output. The default `allowed_extensions` already leaves out `log` and `jsonl`
files, so logs arrive only when a connection lists them, sends `"allowed_extensions": []`
(which SharePoint refuses), or stores them under an admitted type such as `txt`.

If logs are not knowledge sources, exclude them in the connection's `config` with
`excluded_extensions`. `local_file` and `github` connections also accept `exclude_paths` and
`exclude_globs` (for example `["**/*.log", "**/logs/**", "**/*.jsonl"]`). Then re-ingest. An
update replaces `config` whole, so start from
`uv run harborrag connections get PROJECT_ID/CONNECTION_ID -o yaml`; see [Manage projects
and connections](../cli-reference/README.md#manage-projects-and-connections).

If logs are meant to be searched, keep the chunk limits below the embedding model's input
limit, with room for provider-added formatting: `limits.maximum_tokens` in
`config/ingestion/chunking.yaml`, or the `chunking.max_tokens` runtime setting that caps
it. See [Chunking configuration](../configuration/chunking-config.md). Re-ingest after
changing filters or chunk limits; a chunk that already failed is not repaired in place.

## Smoke checks against real services

Smoke checks are manual scripts outside normal pytest discovery that need the matching
extra, credentials and a reachable service. Exit code 2 means a prerequisite is missing,
not a failed check. See
[Real-system smoke checks](../../developers/testing/README.md#real-system-smoke-checks).

## Quality gates

| Failure | What to check |
| --- | --- |
| `make coverage` below 90% | Add package-local tests for the new source branches |
| `make deps-check` | Compare the import against the architecture's allowed-import table |
| `make typecheck` | Source functions need complete annotations under the root mypy policy |
| `make lint` | It runs `ruff format --check` and `ruff check`; run `make format` only when you mean to rewrite files |
| Website build | Check relative Markdown links and run the root website tests |

## Deployment surprises

### Startup asks you to restore the secrets encryption key

If `dev.sh up` reports that the key is blank and the database volume already exists, restore
the original `HARBORRAG_SECRETS_ENCRYPTION_KEY` from your backup to `env/.env.database` and
start again. A new key cannot decrypt the connection credentials already in that database.
See [environment setup](../../developers/deployment/README.md#prepare-the-environment-files)
when setting up a new database.

### Plan a deployment outside local development

The database and Temporal Compose stacks are for local development, not a production
topology: use Temporal Cloud or the official Helm chart with managed persistence. See
[Deployment](../../developers/deployment/README.md) before you build an application image.

### The control database is newer than the API build

The API stops at startup with `control-plane database is at schema revision X, newer than
this build's head Y` when a newer build (another branch or image) already migrated the
same control database. Run that newer build, or back up the database and downgrade it to
`Y` with the newer build's migrations; this build cannot, because it does not ship the
newer revisions. To keep builds from migrating each other's schema, give each its own
`POSTGRES_DB`.
