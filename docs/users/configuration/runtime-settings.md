# Runtime settings

A runtime setting is a value an administrator can change while HarborRAG runs, with no
file edit or restart. A change is stored as an override in the control database; a key
without an override keeps its boot setting, the value read from files and environment
at startup. Connectors, models, Temporal, stores and authentication stay in the files
described in [Configuration](README.md). Over HTTP, use `PATCH /v1/admin/settings`; see
[Read and change settings over HTTP](#read-and-change-settings-over-http).

```bash
harborrag settings set retrieval.top_k=3 --level tenant   # change one key
harborrag settings import settings.yaml --apply           # apply a whole file
harborrag settings schema                                 # list the accepted keys
```

## Settings and their levels

| Key | Type | Levels | Applies | Default |
| --- | --- | --- | --- | --- |
| `retrieval.top_k` | integer 1-100 | tenant, project | `live` | `5` |
| `retrieval.rerank` | boolean | tenant, project | `live` | `false` |
| `capture.max_document_mb` | integer 1-100 | tenant, project, connection | `next_ingestion` | `20` |
| `capture.file_types` | list of file types from the shared list | tenant, project, connection | `next_ingestion` | the shared list |
| `capture.max_pdf_pages` | integer 1-2000 | tenant, project, connection | `next_ingestion` | `200` |
| `parsing.pdf_parser` | `liteparse` or `docling` | tenant, project, connection | `next_ingestion` | `liteparse` |
| `parsing.ocr.enabled` | boolean | tenant, project, connection | `next_ingestion` | `true` |
| `parsing.ocr.languages` | list of language codes | tenant, project, connection | `next_ingestion` | `["en"]` |
| `chunking.max_tokens` | integer 64-4096 | tenant, project, connection | `next_ingestion` | `1200` |
| `chunking.overlap_tokens` | integer 0-512, below `chunking.max_tokens` | tenant, project, connection | `next_ingestion` | `null` |
| `embedding.batch_size` | integer 1-256 | tenant, project | `next_ingestion` | `32` |
| `ingestion.concurrency` | integer 1-64 | tenant, connection | `next_ingestion` | `8` |
| `ingestion.activity_timeout` | ISO 8601 duration `PT30S`-`PT1H` | tenant, connection | `next_ingestion` | `null` |
| `ingestion.max_attempts` | integer 1-10 | tenant, connection | `next_ingestion` | `null` |
| `ingestion.batch_size` | integer 1-500 | tenant, connection | `next_ingestion` | `200` |
| `models.embedding` | `provider:model` | tenant, project | `reindex` | the first deployment of `embed.default_model` in `config/models/models.yaml` |
| `schedules.enabled` | boolean | tenant | `live` | `true` |
| `schedules.min_interval` | ISO 8601 duration `PT1M`-`P1D` | tenant | `live` | `PT15M` |
| `schedules.max_per_connection` | integer 1-50 | tenant | `live` | `5` |

**Applies**: `live` reaches running processes within 10 seconds. `next_ingestion` is
used by the next run. `reindex` needs a re-index, which a settings change cannot start:
`PATCH` answers `409 reindex_required` and stores nothing. A `null` default means no
single value matches what runs use today; see
[Levels and precedence](#levels-and-precedence). What each key does:

- `retrieval.top_k` caps chat retrieval and the MCP `vector_search` default. MCP reads
  the tenant level only, still clamped by `limits.top_k` and `policy.max_results`; on a
  SQLite control database it keeps the `config/mcp/server.yaml` default.
- `retrieval.rerank: true` needs a `rerank` section in the model catalog ([details](#rerank-chat-retrieval)).
- `capture.max_document_mb` lowers each connection's size limit, in MiB; larger files
  and attachments are skipped before download. It never raises a lower connection
  limit; see [Document limits](../connections.md#document-limits).
- `capture.file_types` narrows each connection's `allowed_extensions` (attachments
  only on Jira and Confluence) and never adds a type: `md`, `markdown`, `txt`, `pdf`,
  `docx`, `doc`, `epub`, `odt`, `pptx`, `csv`, `xlsx`, `png`, `jpg`, `jpeg`, `html` (dot
  and case optional). A list sharing no type with the connection's fails the run. As
  with [File type filters](../connections.md#file-type-filters), a full sync removes
  documents of dropped types; an incremental sync leaves them.
- `capture.max_pdf_pages` replaces `max_pages` of the `parser: pdf` definition in
  `config/ingestion/parsers.yaml`; a longer PDF is reported as failed.
- `parsing.pdf_parser` picks the PDF engine; `docling` needs [setup](#what-reprocesses-on-the-next-sync).
- `parsing.ocr.enabled` and `parsing.ocr.languages` control OCR in the image parser and
  the `liteparse` and `docling` PDF engines (others keep their own); `liteparse` uses
  the first language code, `docling` all of them, the image parser joins them with `+`.
- `chunking.max_tokens` caps `maximum_tokens` of every profile in
  `config/ingestion/chunking.yaml`; route chunks keep their 512-token cap.
- `chunking.overlap_tokens` sets every profile's overlap, kept below its
  `target_tokens`; a value at or above the effective `chunking.max_tokens` gets `422`.
- `embedding.batch_size`: chunks per embedding request. `ingestion.batch_size`:
  documents per batch. `ingestion.concurrency`: documents processed at once (an explicit
  `document_concurrency` on an SDK `IngestionRequest` wins). `ingestion.max_attempts`:
  attempts per document step, the first included. `ingestion.activity_timeout`: limit
  on one attempt of each step (fetch, parse, every release stage, publish).
- `schedules.enabled: false` stops every schedule of `/v1/admin/schedules` in the
  tenant, for maintenance: each slot is recorded as skipped with the reason
  `disabled_by_setting`, and `next_run_at` reads `null`.
  `POST /v1/admin/schedules/{schedule_id}/trigger` still starts a run. Declared
  schedules in `config/sources/schedules.yaml` ignore the key. See
  [Scheduled ingestion](../scheduled-ingestion.md#stop-every-schedule-for-maintenance).
- `schedules.min_interval` is the shortest `interval`, or gap between `cron` runs, that
  a schedule may have, and `schedules.max_per_connection` the number of schedules one
  connection may have. Both are checked when
  `PUT /v1/admin/schedules/{schedule_id}` creates or changes a schedule; changing them
  leaves existing schedules as they are.
- Keys starting with `database.`, `redis.`, `temporal.`, `qdrant.`, `graph.`,
  `listeners.`, `auth.`, `telemetry.` or `secrets.` are boot-only and always refused.

`GET /v1/admin/settings/schema` returns this table as JSON grouped by prefix
(`{"groups": [{"name", "title", "settings"}]}`); each setting has `key`, `type`,
`default`, `levels`, `applies`, `description`, and `min`/`max` or `enum` where relevant.

Runs are pinned: the process that prepares an ingestion (HTTP, CLI or schedule) resolves
settings once and stores them with the run as its `settings_revision`. Pausing,
recovery and retries keep the root run's values, except that a `retry-failures` run
uses the boot `ingestion.activity_timeout` and `ingestion.max_attempts`.

A change to the connection itself leaves `settings_revision` as it is. The run's
`connection_revision` shows that change: the connection's runs share it while its
`config`, `advanced` settings and credentials stay the same, and the first run after a
change to any of them has a new one. Another connection never shares it, even with the
same settings. A new value behind the same secret reference, such as `env:JIRA_TOKEN`,
does not change it. It is `null` for a `retry-failures` run, whose documents keep the
connection version of the original run.

## Levels and precedence

A level is `tenant`, `project:<project_id>` or
`connection:<project_id>/<connection_id>`; no level means `tenant`. The most specific
override wins (default, then tenant, project, connection). An override is accepted only
at the levels its key lists. Without an override, the boot setting below applies; the
registry default equals its shipped value, or is `null` when that value differs per
profile or step or is out of range (such as the shipped 12 document attempts).

| Key | Boot setting in charge until overridden |
| --- | --- |
| `retrieval.top_k` | `tools.vector_search.defaults.top_k` in `config/mcp/server.yaml` (MCP); `HARBORRAG_CHAT_RETRIEVAL_TOP_K` (chat) |
| `capture.max_document_mb` | each connection's `max_file_size_bytes` or `max_attachment_size_bytes`, 20 MiB when unset |
| `capture.file_types` | each connection's `allowed_extensions` |
| `capture.max_pdf_pages` | `max_pages` of the enabled `parser: pdf` definition in `config/ingestion/parsers.yaml` |
| `parsing.pdf_parser` | the enabled `parser: pdf` definition of `config/ingestion/parsers.yaml` |
| `parsing.ocr.enabled`, `parsing.ocr.languages` | the OCR settings of the PDF engines and the image definition in `config/ingestion/parsers.yaml` |
| `chunking.max_tokens` | `maximum_tokens` of each profile in `config/ingestion/chunking.yaml` |
| `chunking.overlap_tokens` | `overlap_tokens` of each profile in `config/ingestion/chunking.yaml` |
| `ingestion.concurrency` | `ingestion.document_concurrency` in `config/temporal.yaml` or `HARBORRAG_TEMPORAL_INGESTION_DOCUMENT_CONCURRENCY` |
| `ingestion.activity_timeout` | each step's own timeout: 30 minutes for fetch and parse, 60 for each release stage, 5 for publish |
| `ingestion.max_attempts` | `retries.document.maximum_attempts` in `config/temporal.yaml` |
| `ingestion.batch_size` | `ingestion.batch_size` in `config/temporal.yaml` or `HARBORRAG_TEMPORAL_INGESTION_BATCH_SIZE` |

`retrieval.rerank` and `embedding.batch_size` have no boot setting: until overridden,
chat does not rerank and the encoder sends 32 chunks per request. Nor do the
`schedules.*` keys, which apply only to the schedules of `/v1/admin/schedules`. A key at
its default reports the registry default, so `GET` shows `5` for `retrieval.top_k` even
if `HARBORRAG_CHAT_RETRIEVAL_TOP_K` is `8`; see [Upgrading](../upgrading/README.md).

## Rerank chat retrieval

`retrieval.rerank: true` makes chat reorder passages with the catalog's rerank model.
The shipped `config/models/models.yaml` has one only when `HARBORRAG_RERANKER_MODEL` is
set; see
[Send Cohere embeddings and reranking through a gateway](model-config.md#send-cohere-embeddings-and-reranking-through-a-gateway).

- Only chat reads it (HTTP and `harborrag chat`), at the same level as
  `retrieval.top_k`: the session's project, or the one project a one-off question
  names, else the tenant. The MCP `vector_search` tool does not rerank.
- Retrieval fetches four times `top_k` passages (at most 100, never fewer than
  `top_k`); the rerank model orders them and chat keeps the first `top_k`.
- Results carry `rerank_score` in `metadata` (not in chat citations). `relevance` stays
  the lane's similarity, which `HARBORRAG_CHAT_RETRIEVAL_MIN_RELEVANCE` and the MCP
  `score_threshold` compare against. A rerank provider error fails the retrieval: while
  the provider is down, HTTP chat answers `503 dependency_unavailable`.
- `PATCH` and `harborrag settings import` refuse `true` with `422 validation_error`
  (`field = "retrieval.rerank"`) unless the catalog names a rerank model.
- The API reads the rerank model at startup: restart it after you set or remove
  `HARBORRAG_RERANKER_MODEL`. If the model is gone while the override is on, chat
  serves retrieval order and logs a warning per turn.

## What reprocesses on the next sync

A document's processing identity is the set of inputs that decide how it is parsed and
chunked, including the parsing and chunking settings.

> **Warning:** these changes make the next sync of each affected connection reprocess
> **all** of its documents:
>
> - the first `parsing.*` or `chunking.*` override that changes how its documents are
>   parsed or chunked, and removing that override again;
> - any edit to `config/ingestion/parsers.yaml`, for every connection, with or without
>   a `parsing.*` override. HarborRAG never edits the shipped `parsers.yaml` and
>   `chunking.yaml`, because their bytes are part of the identity.

An override that matches what already applies changes nothing (for example
`parsing.ocr.enabled: true` while OCR already runs, or `chunking.max_tokens` at or above
every profile's `maximum_tokens`). `capture.*`, `embedding.*`, `ingestion.*`,
`retrieval.*` and `schedules.*` keys never change the identity.

`parsing.pdf_parser: docling` also needs a single-`docling`-engine `parser: pdf`
definition in `config/ingestion/parsers.yaml` (added by the operator with
`enabled: false`) and the docling extra in the worker image. Put the same file in the
API and the worker before you set the override (dev Compose mounts one `config/` into
both; restart them), or API-started and scheduled runs carry different identities and
reprocess on alternate syncs. Without the definition, documents fail with
`document_release_parser_unavailable` (retryable): add it, then call
`POST /v1/admin/ingestions/{ingestion_id}/retry-failures`, which replays the run's
pinned parser. Documents published by a retry keep that run's identity, so the first
sync after the edit reprocesses them once more; see
[Use docling for PDFs](../upgrading/2.0.0-reference.md#use-docling-for-pdfs).

## Read and change settings over HTTP

Calls need a HarborRAG key in `$TOKEN`, on the dev stack too; see
[Configure API authentication](workspace-mode.md#configure-api-authentication).

`GET /v1/admin/settings?level=<level>` returns the overrides at the level;
`effective=true` returns every key's `{value, origin}`. The `ETag` header carries the
revision (`W/"rev-3"`); the body carries `revision: "rev_3"` (empty log: `rev_0`).
`PATCH /v1/admin/settings?level=<level>` takes a JSON object and requires `If-Match`:
the last `ETag`, or `*`.

```bash
curl -s -X PATCH -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: DEFAULT" \
  -H "If-Match: *" -H "Content-Type: application/json" \
  -d '{"retrieval.top_k": 3}' \
  "http://127.0.0.1:8000/v1/admin/settings?level=tenant"
```

The response lists `changed` items `{key, from, to, applies}` (`from`: previous
effective value at the level; `to`: new override). A `null` value removes an override;
`dry_run=true` saves nothing; a no-op write adds no revision; a refused key saves nothing.

| Status | Cause |
| --- | --- |
| `403 forbidden` | role too low: `PATCH /v1/admin/settings` needs `admin`; `GET /v1/admin/settings` needs `admin`, or `ingestor` for `connection:` levels; `GET /v1/admin/settings/schema` needs `ingestor` |
| `409 reindex_required` | the key applies as `reindex` |
| `412 precondition_failed` | `If-Match` is stale: someone else changed settings first |
| `422 validation_error` | no `If-Match` (`field = "If-Match"`); unknown key; wrong type or range; a `capture.file_types` entry outside the shared list; `chunking.overlap_tokens` at or above the effective `chunking.max_tokens`; key not allowed at the level; boot-only key; `retrieval.rerank: true` with no `rerank` section in the catalog; `?reindex=true`; malformed `level` |
| `422 reference_not_found` | the project or connection in `level` does not exist (`field = "level"`) |

`harborrag settings get`, `harborrag settings set` and `harborrag settings schema` call
these routes with the same checks; `set` sends the current `ETag` as `If-Match`. See
[Read and change runtime settings](../cli-reference/README.md#read-and-change-runtime-settings).

## Seed file and drift

`config/settings.yaml` (optional, git-ignored; path `HARBORRAG_SETTINGS_SEED_PATH`,
`/app/config/settings.yaml` in the API image) seeds the tenant named by
`HARBORRAG_TENANT_ID` once, at the first API start when that tenant has no revisions.
Each key becomes an override, so list only keys you mean to change. Later starts do not
re-apply it: if it differs from the stored values, the API logs
`control_plane.settings_file_drift config_path=<path> keys_count=<n>` and keeps the
stored values. To see which keys differ, run `harborrag settings import <file>`; add
`--apply` to store the file's values.
The seed file, `import` and `export` share one shape. Keys may be dotted or nested.
Top-level entries other than `version` (`1` when present), `projects` and
`connections` are tenant level.

```yaml
version: 1
retrieval.top_k: 3
projects:
  demo:
    retrieval.top_k: 8
connections:
  "demo/docs-folder":
    chunking.max_tokens: 512
    parsing.ocr.languages: [en, vi]
```

## Import and export from the CLI

`harborrag settings import settings.yaml` is a dry run; `--apply` writes the file as
one revision, and `--prune` also removes stored overrides the file lacks, at any level.
An invalid file exits `2`, names the file and key, and applies nothing; boot-only keys
are reported and skipped. `harborrag settings export --level tenant --file settings.yaml`
writes registry keys only (stdout without `--file`; every level without
`--level`), skipping overrides of deleted projects or connections with a note on
stderr. Both take global options such as `-o json` and `--tenant` (default:
`HARBORRAG_TENANT_ID`, else the profile's tenant, else the tenant in `env/.env.api`,
else `DEFAULT`). Imports are logged under the operator's `user@host`.
`import --apply` into a tenant with no data asks before creating it; without a
terminal it exits 2 unless you pass `--yes`. From a repository checkout,
`settings import --apply` and `settings export --file` refuse the local SQLite control
database until `HARBORRAG_CONTROL_DB_URL` points at the stack's Postgres; see
[Run from a repository checkout](../cli-reference/README.md#run-from-a-repository-checkout).

## Propagation and outages

Writes notify every process through Postgres `LISTEN`/`NOTIFY`, and each process polls
the revision every 5 seconds (covering SQLite and missed notifications), so a change
reaches every process within 10 seconds. The first settings load of a tenant must
succeed: if Postgres is down, the call fails rather than serving defaults. If a later
reload fails, the process keeps its last snapshot and logs
`config.settings_cache_stale error_type=<type> tenant_id=<id>`; `/readyz` reports
`postgres: fail` until the database returns and the cache reloads.
