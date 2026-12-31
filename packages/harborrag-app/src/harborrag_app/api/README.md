# Control Plane API

Run HarborRAG's HTTP API, find its routes, and look up its errors, authentication, limits
and settings. These are contributor notes for the `harborrag_app.api` package.

- [Start the local API and check that it responds](#install-and-run).
- [Find where a route is wired](#composition) and [export the OpenAPI contract](#openapi).
- For application examples, see [Chat](../../../../../docs/users/chat/README.md),
  [Connections](../../../../../docs/users/connections.md), and
  [Runtime settings](../../../../../docs/users/configuration/runtime-settings.md).

The package is HarborRAG's FastAPI boundary. It validates HTTP input, authenticates
callers, delegates each operation to transport-neutral code it shares with the CLI, and
maps results onto stable HTTP responses. Connector execution, parsing, chunking, indexing
and Temporal workflow rules stay outside this package.

The public API lives under `/v1`. The probes `/healthz` and `/readyz` sit at the root, and
Prometheus `/metrics` answers only on the separate ops port. `/` redirects to `/docs`
while the documentation is enabled, and to `/healthz` when it is disabled.

## Install and run

Install the API dependencies from a repository checkout:

```bash
uv sync --package harborrag-app --extra api
```

Start the API on its public port and its ops port:

```bash
HARBORRAG_PORT=8000 HARBORRAG_OPS_PORT=9465 \
  uv run python -m harborrag_app.api.serve
```

`python -m harborrag_app.api.serve` runs one application on two sockets. Plain
`uvicorn harborrag_app.api.app:create_fastapi_app --factory` still works, but then no
socket serves `/metrics`.

For the local Docker stack, start everything and check the probe:

```bash
scripts/deployment/dev.sh up
curl --fail http://127.0.0.1:8000/healthz
```

Which `env/` file holds the API's values, the loopback-only port publishing, the
generated metrics scrape token and `dev.sh api` for the API alone are in the
[deployment guide](../../../../../docs/developers/deployment/README.md#run-the-api-and-worker).

## Composition

The application lifespan builds one `AppService` and closes it at process shutdown.
`AppService` is defined in `harborrag_runtime.application` and built through the runtime's
production composition. Its control database is `HARBORRAG_CONTROL_DB_URL`, a local SQLite
file by default. Outside `HARBORRAG_ENV=dev`, SQLite is refused at startup. The process also refuses to
start while `HARBORRAG_AUTH_MODE` or `HARBORRAG_AUTH_SECRET` is set; see
[Authentication, keys and tenants](#authentication-keys-and-tenants).

The lifespan also wraps the `AppService` in `LocalOperations`, the in-process
implementation of the `Operations` port in `harborrag_app/operations/`. Every `/v1` route
takes it through `OperationsDependency` and the caller and tenant through
`ScopeDependency`, both in `dependencies.py`. `/v1/me` takes `AuthorizedDependency`
instead of a scope, because it reads only the key's own access.

Each route parses its input, calls the port method named after it, and turns the result
into the status code and headers: `ETag`, `Location`, `Idempotency-Replayed`, and the
`text/event-stream` body of an ingestion's events or a streamed chat completion. The
probes and the lifespan's background loops call the `AppService` directly.

One of those loops runs the worker for the slots of `/v1/admin/schedules`. It polls the
Temporal task queue that `HARBORRAG_SCHEDULE_TASK_QUEUE` names (`harborrag-schedules`)
in the API process, because a slot starts its run through the code path of
`POST /v1/admin/ingestions`, which only the API composes; every API replica polls it.
When the worker fails, for example while Temporal is unreachable, the loop logs
`api.schedule_slot_worker_failed` and starts it again after 30 seconds. A
missing Temporal SDK stops the loop with `api.schedule_slot_worker_unavailable`.

## Routes

The live schema at `/openapi.json` is authoritative. Each `/v1` operation carries
`x-access` (its class: `protected` or `admin`), `x-action` and `x-min-role`
(the lowest key role: `reader`, `ingestor` or `admin`), taken from the route registry the
key check also reads.

| Method | Path | Class and lowest role | Behavior |
| --- | --- | --- | --- |
| `GET` | `/healthz` | none | Liveness; calls no dependency |
| `GET` | `/readyz` | none | `200` when Postgres, Redis, Temporal, Qdrant and the graph store answer, else `503`; same body both ways. When `HARBORRAG_ACCESS_DB_URL` names another host or port than the control database, that server must answer too, as the check `access` |
| `GET` | `/v1/me` | `protected`, `reader` | The key's caller, groups, grants and highest role; see [`GET /v1/me`](#get-v1me) |
| `POST` | `/v1/search` | `protected`, `reader` | The passages the key may read, best first, as `items` with `Cache-Control: no-store`; `project_ids` and `source_ids` narrow the search and answer `404 not_found` for anything outside the grants, `filters` only narrow, and a `facet.*` filter answers `403 graph_search_closed` |
| `GET` | `/v1/evidence/{evidence_id}` | `protected`, `reader` | One passage by the `evidence_id` of a search hit, with the hit's fields except `score` and `relevance`, and `Cache-Control: no-store`; a passage outside the key's grants answers `404 not_found`, the same as an unknown ID, after the same single permission lookup, and `503 dependency_unavailable` while the permission store cannot be read |
| `GET` | `/v1/admin/source-types` | `admin`, `ingestor` | Source types with their credential and config schemas |
| `GET` | `/v1/admin/connections` | `admin`, `ingestor` | Connections in the tenant, cursor-paged (`project_id`, `source_type`, `status` including `deleting`, `scheduled`); each carries its `next_run_at` and the `source_id` that access grants name |
| `GET` `PUT` `DELETE` | `/v1/admin/projects/{project_id}/connections/{connection_id}` | `admin`, `ingestor` | Read, create or update, delete a connection |
| `POST` | `/v1/admin/projects/{project_id}/connections/{connection_id}/test` | `admin`, `ingestor` | Test a connection |
| `POST` `GET` | `/v1/admin/ingestions` | `admin`, `ingestor` | Start an ingestion of the connection named in the body; list runs (`project_id`, `connection_ref`, `status`, `trigger`, `schedule_id`, `created_after`, `limit`, `cursor`) |
| `GET` | `/v1/admin/ingestions/{ingestion_id}` | `admin`, `ingestor` | One run in the explorer `Ingestion` shape |
| `GET` | `/v1/admin/ingestions/{ingestion_id}/documents` | `admin`, `ingestor` | Per-document results, `?status=all\|succeeded\|skipped\|failed` |
| `GET` | `/v1/admin/ingestions/{ingestion_id}/events` | `admin`, `ingestor` | Server-Sent Events of one run: `run.status`, `stage.progress`, `document.failed`, `run.completed` |
| `POST` | `/v1/admin/ingestions/{ingestion_id}/pause`, `/resume`, `/cancel` | `admin`, `ingestor` | `200` with the run after waiting for the new status; `409 invalid_state` from a state that cannot take the action |
| `POST` | `/v1/admin/ingestions/{ingestion_id}/retry-failures` | `admin`, `ingestor` | `202` with the new run and `Location` |
| `GET` | `/v1/admin/failures` | `admin`, `ingestor` | Failure inbox with `counts` and optional `total` |
| `POST` | `/v1/admin/failures/retry` | `admin`, `ingestor` | Retry failures by `ids` or `filter`; one run per original run; `409` when none match |
| `GET` | `/v1/admin/schedules` | `admin`, `ingestor` | Schedules in the tenant, newest first, each with its latest slot (`project_id`, `source_id`, `connection_ref`, `operation`, `state`, `enabled`, `due_before`, `limit`, `cursor`) |
| `POST` | `/v1/admin/schedules` | `admin`, `ingestor` | Create the one schedule of a source (`201`, `Location`, `ETag`); `409` when the source has one, `404` when it does not exist |
| `GET` `PATCH` `DELETE` | `/v1/admin/schedules/{schedule_id}` | `admin`, `ingestor` | Read a schedule with its last 20 slots; change its cron, time zone, mode or overlap policy with `If-Match` (`200`); delete one (`204`) |
| `POST` | `/v1/admin/schedules/{schedule_id}/pause`, `/resume` | `admin`, `ingestor` | `200` with the schedule and its `ETag`; pausing a paused or resuming an active schedule changes nothing, `ETag` included |
| `POST` | `/v1/admin/schedules/{schedule_id}/trigger` | `admin`, `ingestor` | `202` with the new run and `Location`; the run acts as the schedule, even while it is paused |
| `GET` | `/v1/admin/settings` | `admin`, `ingestor` | Read the overrides or the effective values at a `level` |
| `PATCH` | `/v1/admin/settings` | `admin`, `admin` | Change settings at a `level`, with `If-Match` |
| `GET` | `/v1/admin/settings/schema` | `admin`, `ingestor` | The runtime settings by group: type, range, levels, when a change applies, description |
| `GET` | `/v1/admin/projects` | `admin`, `admin` | Projects in the tenant, cursor-paged |
| `GET` `PUT` `DELETE` | `/v1/admin/projects/{project_id}` | `admin`, `admin` | Read, create or update, delete a project |
| `POST` `GET` | `/v1/admin/users` | `admin`, `admin` | Add a user (`201`, `409 already_exists` for an email in any case); list the tenant's users by user ID |
| `POST` `GET` | `/v1/admin/groups` | `admin`, `admin` | Create a group (`201`, `409` for a name in use); list groups by group ID |
| `DELETE` | `/v1/admin/groups/{group_id}` | `admin`, `admin` | Delete a group (`204`); `409 in_use` while it has grants, members or keys |
| `POST` `GET` | `/v1/admin/groups/{group_id}/members` | `admin`, `admin` | Add a user to a group (`201`); list its members by user ID |
| `DELETE` | `/v1/admin/groups/{group_id}/members/{user_id}` | `admin`, `admin` | Remove a member (`204`); `409 in_use` when it would leave the tenant with no admin |
| `POST` `GET` | `/v1/admin/grants` | `admin`, `admin` | Give a group a role on the tenant, a project or a source (`201`); list the grants the caller's admin grants cover, filtered by `group_id` |
| `DELETE` | `/v1/admin/grants/{grant_id}` | `admin`, `admin` | Revoke a grant (`204`); `409 in_use` when it would leave the tenant with no admin |
| `POST` `GET` | `/v1/admin/keys` | `admin`, `admin` | Issue a key to a user or a service group (`201`, `Cache-Control: no-store`, secret shown once); list keys without secrets |
| `DELETE` | `/v1/admin/keys/{key_id}` | `admin`, `admin` | Revoke a key (`204`), always allowed, with the fixed reason "revoked through the admin API" |
| `GET` | `/v1/admin/access/explain` | `admin`, `admin` | Whether `user_id` may read `document_id` now, and by which grant |
| `GET` | `/v1/projects/{project_id}/connections` | `protected`, `reader` | The project's connections whose source the key's grants cover; `404 not_found` for a project outside the grants |
| `POST` `GET` | `/v1/chat/sessions` | `protected`, `reader` | Create a session scoped to one project for its life (`404 not_found` for a project that does not exist or lies outside the key's grants, and no session is created); list the caller's own, newest first, `q` searches titles |
| `GET` | `/v1/chat/sessions/{session_id}/messages` | `protected`, `reader` | A session's messages, newest first, with citations, `trace_id` and `redacted`; an answer made under other access than the key has in the tenant now, or that cites a document the key can no longer read, comes back with empty `content`, no citations and `redacted: true`. `404 not_found` for another reader's session |
| `POST` | `/v1/chat/completions` | `protected`, `reader` | Answer one question in mode `instant` or `classic`, in a session (stored in its history under `completion_id`) or as a one-off, reading only what the key's grants cover and never the knowledge graph; the explorer completion body with `[n]` citations and `usage`, as JSON or SSE. A project or connection outside the grants is `404 not_found`, and a `facet.*` filter `403 graph_search_closed` |

The `citation.locator` of a search hit or an evidence read and a chat citation's `url`
keep a source link only when it is a plain `http` or `https` page, without a signature
or fragment. Any other link is left out, and so is a link to the host of
`HARBORRAG_OBJECT_STORE_ENDPOINT_URL`, to Amazon S3, Google Cloud Storage or Azure Blob
Storage, or with an object-store signature. The whole host counts, on any port and with
its subdomains, so give the object store a name that no source site shares. A second,
public name of the same store is not known to HarborRAG. A locator holds only that `uri`, the
`source_element_ids` and the line, offset or page ranges.

The calls of the users, groups, grants and keys routes are in
[Administer access](../../../../../docs/users/access-administration.md).
The request and response details of the ingestion and failure routes, including the
event stream's frames, resume and deadline, are in
[Start and control ingestions](../../../../../docs/users/connections.md#start-and-control-ingestions)
and [Review and retry failures](../../../../../docs/users/connections.md#review-and-retry-failures).
The settings calls are in
[Runtime settings](../../../../../docs/users/configuration/runtime-settings.md#read-and-change-settings-over-http),
the schedule routes in
[Scheduled ingestion](../../../../../docs/users/scheduled-ingestion.md), and the chat
routes in the [Chat guide](../../../../../docs/users/chat/README.md).

A run in another tenant is `404 not_found`, and every `/v1` route takes the optional
`?tenant_id` parameter described in [Authentication, keys and tenants](#authentication-keys-and-tenants).
A failure's `stage` is one of `capture`, `interpret`, `commit`, `derive` and
`publish`, mapped from the workflow activity that failed:

| Activity | Stage |
| --- | --- |
| `FetchAndCaptureRaw` | `capture` |
| `ParseAndNormalize`, `ChunkAndValidate` | `interpret` |
| `PersistCanonical`, `SyncContentUnits` | `commit` |
| `EncodeChunks`, `BuildProjections`, `WriteVectorProjection`, `WriteGraphProjection`, `BuildRelations` | `derive` |
| `VerifyProjections`, `PublishVersion` | `publish` |
| Any other activity | `capture` |

The `links` of a run point at the Temporal and Grafana UIs named by
`HARBORRAG_TEMPORAL_UI_URL` and `HARBORRAG_GRAFANA_URL`, and are empty strings when those
are unset. `links.langfuse` and `trace_id` are empty, and `run_id` is the run's
`ingestion_id`.

Every route that predates v2.0.0, including `/api/v1/*`, `/v1/connections`,
`/v1/ingestions*`, `/v1/agent/*`, `/v1/retrieval/*`, `/v1/graph/*`, `/v1/memory/*` and
`/v1/schedules/*`, answers `404 not_found` with no deprecated alias. Passage search is
`POST /v1/search`, which searches as the presented key. The replacements are listed
in [Removed routes](../../../../../docs/users/connections.md#removed-routes).

## Errors and request tracing

Every 4xx and 5xx response, except `/readyz`, has `Content-Type: application/json` and
one envelope:

```json
{
  "error": {
    "code": "validation_error",
    "message": "Request validation failed",
    "details": [{"field": "name", "issue": "Input should be a valid string"}],
    "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736"
  }
}
```

- `code` comes from the catalog in `operations/errors.py` (`CATALOG`), which the CLI
  shares; clients branch on `code`, never on `message`.
- `details` is `null`, an object, or for `validation_error` a list of `{field, issue}`.
  A body that is not valid JSON fails on field `body`. A key the request does not define
  fails on its parent, such as `body`, with the issue `unknown field`, so the response
  never repeats that key.
- When `postgres`, `redis`, `temporal`, `qdrant` or `graph` (FalkorDB) is unreachable, too
  busy, or refuses HarborRAG's own credentials, and no service handles that itself, the
  answer is `503 dependency_unavailable` with that name in `details.dependency`.
- A `405` keeps its `Allow` header and uses code `method_not_allowed`.
- An ID that is empty, holds a control character or is over 128 characters (192 for a
  `connection_ref`) is `422 validation_error` before any lookup, because PostgreSQL cannot
  store a NUL and would answer like an outage. Type a new ID field as `StorableId` from
  `operations/schemas/common.py`. The connection picker alone answers `404 not_found`.
- A schedule create or patch answers `400 validation_error`, not `422`, when its body or
  timetable is invalid.

Every response carries `X-Trace-Id`, 32 lowercase hex characters that also appear in the
logs. The API keeps a valid `X-Trace-Id` or W3C `traceparent` the caller sends, and mints
one otherwise.

## Authentication, keys and tenants

A HarborRAG key is the only credential on `/v1`. Every route except the probes needs
`Authorization: Bearer <key>`. JWTs and `HARBORRAG_AUTH_MODE=none` no longer exist: the
process refuses to start while `HARBORRAG_AUTH_MODE` or `HARBORRAG_AUTH_SECRET` is set
(`REMOVED_AUTH_VARIABLES` lists the names), and names the variable in the error. Issue
the first key with `harborrag auth bootstrap-admin`; see
[Issue keys with `auth bootstrap-admin`](../../../../../docs/users/upgrading/2.1.0.md#5-issue-keys-with-auth-bootstrap-admin).

Each route checks, in order, the key, the tenant and the key's role; a failed check never
reaches the handler:

- A missing, invalid, expired or revoked key is `401 unauthenticated` with
  `WWW-Authenticate: Bearer`, and one message whatever check failed. A revoked key can
  keep working for up to `HARBORRAG_ACCESS_CACHE_TTL_SECONDS` (60).
- A tenant over 128 characters, or a header and query that disagree, is
  `422 validation_error`.
- A key belongs to one tenant, and a request that names none acts in it. A request names
  a tenant with `X-Tenant-Id` or `?tenant_id=`. Naming another tenant is `404 not_found`
  unless the key's grants span every tenant, and such a key that names none gets
  `400 tenant_required`. See
  [Tenants](../../../../../docs/users/connections.md#tenants).
- A target outside the key's grants is `404 not_found`, the same answer as a missing one.
- A role below the route's lowest role is `403 forbidden`. Roles stack:
  `reader < ingestor < admin`, and a grant covers a tenant, a project or one source. The
  management routes (`/v1/admin/*`) need a tenant-wide grant of the route's role, so a
  project-scoped ingestor or admin gets `403 forbidden` on them for now.
- Permissions that cannot be read are `503 dependency_unavailable`; there is no
  unrestricted fallback. Keys not verified in the last hour share a few lookups at a time,
  so a flood of invented keys cannot hold every database connection; one that waits over a
  second for its turn gets the same `503`, with `Retry-After: 1`. The API logs *too many
  key checks are waiting* at WARNING for it.

### `GET /v1/me`

`GET /v1/me` describes the key that made the request and reads nothing else. The body
holds `principal_id` (`user:<id>` or `group:<id>`), `caller_kind` (`user` or `service`),
`user_id` (`null` for a service key), `key_id`, `tenant_id`, `group_ids`, `grants`,
`role` and `legacy_owner`. Each grant has `grant_id`, `group_id`, `tenant_id`,
`project_id`, `source_id`, `all_tenants` and `role`; `role` is the highest role among
them, or `null` without grants. `legacy_owner` is the old owner, such as `user-alex`,
that a key moved from an earlier release acts for in conversations, else `null`. The
body carries no name, email or key secret.

## Rate limits and deadlines

Each `/v1` call is charged, after the checks above pass, to a sliding one-second window
per principal: `HARBORRAG_HTTP_RATE_DEFAULT` (10) calls per second, or
`HARBORRAG_HTTP_RATE_CHAT` (2) for `POST /v1/chat/completions`. A full window is
`429 rate_limited` with an integer `Retry-After`. The windows live in the capacity Redis
when it is configured; when Redis is unreachable, calls go through. The probes and
`/metrics` are never limited.

Chat completions and the ingestion, failure and schedule routes also pass a per-minute
and in-flight capacity limiter at the user, principal and tenant scopes. Its variables
and rules are in
[Request rates and concurrency](../../../../../docs/users/chat/limits.md#request-rates-and-concurrency).

A handler that runs past `HARBORRAG_API_REQUEST_TIMEOUT_SECONDS` (120) is
`504 deadline_exceeded`; a chat completion with `stream: true` must open its stream within
it. Streamed bodies, a chat completion's and an ingestion's events, have their own
`HARBORRAG_API_STREAM_TIMEOUT_SECONDS` (600) and end with an `error` frame.

Both event streams, an ingestion's events and a streamed chat completion, run the
request's key check again at least every `HARBORRAG_ACCESS_CACHE_TTL_SECONDS` (60) while
they are open, with the route's action on the request's tenant. A failed check ends the
stream with one `error` frame `{"code", "message"}` in the error envelope's terms, such as
`unauthenticated` for a revoked key. The chat check is a reader check, so it does not end
when the key loses grants in its own tenant; the ingestion check ends once the key's
grants no longer allow ingestions in the tenant.

A stream whose events can no longer be read, for example because Postgres went down, ends
with one such `error` frame too, here `dependency_unavailable`, and the API logs
`api.stream_failed`.

## Writes and paging

| Mechanism | Rule |
| --- | --- |
| `ETag` | `W/"rev-<n>"` on reads and successful writes of projects, connections, schedules and settings |
| `If-Match: <etag>` | The write fails with `412 precondition_failed` unless it matches; settings `PATCH` without it is `422` on field `If-Match` |
| `If-Match: *` | Connection `PUT` update only; settings `PATCH` applies to the current revision |
| `If-None-Match: *` | Project and connection `PUT` create only |
| `Idempotency-Key` | `POST /v1/chat/completions` only: the same key and body within 24 h replay the stored answer without a model call; see [Retry without duplicates](../../../../../docs/users/chat/limits.md#retry-without-duplicates) |
| Paging | `?limit=` 1-100 (20 by default) and `?cursor=`; the body is `{"items": [...], "next_cursor": null}`. A cursor the server did not issue is `422` on field `cursor` |

## Metrics

`GET /metrics` answers only on `HARBORRAG_OPS_PORT` (9465), and only to
`Authorization: Bearer <HARBORRAG_METRICS_SCRAPE_TOKEN>`. Any other credential, a
HarborRAG key included, is `401`; any other path on the ops port is `404`, and the public port has
no `/metrics`. The body is the API registry in the Prometheus
`text/plain; version=0.0.4` format: HTTP request counters and durations by route
template, build information, process metrics, and `harborrag_schedule_slots_total`, the
`/v1/admin/schedules` slots this replica's slot worker and `trigger` calls recorded, by
`outcome` and `reason`. Each replica counts only its own slots, so alerts `sum()` across
replicas. Ingestion counters come from the worker's own metrics port.

The monitoring stack's Prometheus must send the same token; how it reads it, and what a
mismatch looks like, is in
[Run the monitoring stack](../../../../../docs/developers/deployment/README.md#run-the-monitoring-stack).

## Settings

API process settings use the `HARBORRAG_` prefix. The model is `ApiSettings` in
`settings.py`; the runtime variables at the end of the table come from `RuntimeSettings`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `HARBORRAG_HOST` | `127.0.0.1` | Bind host for both sockets; containers override it to `0.0.0.0` |
| `HARBORRAG_PORT` | `8000` | Public port |
| `HARBORRAG_OPS_PORT` | `9465` | Ops port serving `/metrics`; must differ from the public port |
| `HARBORRAG_METRICS_SCRAPE_TOKEN` | unset | Bearer token Prometheus sends to `/metrics`; unset refuses every scrape |
| `HARBORRAG_ENV` | `dev` | `dev`, `staging` or `prod` process policy |
| `HARBORRAG_ACCESS_DB_URL` | control database in `dev` | Read-only `harborrag_search` login for permission lookups; required outside `dev` |
| `HARBORRAG_ACCESS_CACHE_TTL_SECONDS` | `60` | Seconds a resolved key is reused, 1 to 60; also the longest time between an open event stream's key checks |
| `HARBORRAG_CORS_ORIGINS` | `[]` | JSON list of allowed browser origins |
| `HARBORRAG_DOCS_ENABLED` | `true` in `dev` | Enables Swagger at `/docs` and `/openapi.json` |
| `HARBORRAG_MAX_REQUEST_BODY_BYTES` | `1048576` | Largest body accepted before parsing |
| `HARBORRAG_HTTP_RATE_DEFAULT` | `10` | Calls per second per principal on every `/v1` route |
| `HARBORRAG_HTTP_RATE_CHAT` | `2` | Chat completions per second per principal |
| `HARBORRAG_API_CAPACITY_REDIS_URL` | unset | Redis for the rate windows and the capacity leases; required outside `dev` |
| `HARBORRAG_API_CAPACITY_ALLOW_INSECURE_REMOTE` | `false` | Development-only acknowledgement for remote plaintext Redis |
| `HARBORRAG_API_REQUESTS_PER_MINUTE` | `60` | Capacity-limited calls per principal per minute |
| `HARBORRAG_API_MAX_INFLIGHT_PER_PRINCIPAL` | `4` | Concurrent capacity-limited calls per principal |
| `HARBORRAG_API_REQUEST_TIMEOUT_SECONDS` | `120` | Deadline of every `/v1` handler |
| `HARBORRAG_API_STREAM_TIMEOUT_SECONDS` | `600` | Deadline of one streamed body |
| `HARBORRAG_CONTROL_DB_URL` | local SQLite | Control-plane SQLAlchemy URL |
| `HARBORRAG_SETTINGS_SEED_PATH` | `config/settings.yaml` | Seed file for runtime settings, read once when the tenant has no revisions; later differences log `control_plane.settings_file_drift` |
| `HARBORRAG_TEMPORAL_CONFIG_PATH` | `config/temporal.yaml` | Temporal connection, queues, retries, worker and workflow configuration |
| `HARBORRAG_TEMPORAL_TARGET` | value from YAML | Optional Temporal frontend override |
| `HARBORRAG_TEMPORAL_API_KEY` | unset | Secret API credential; keep it outside tracked YAML |
| `HARBORRAG_TEMPORAL_NAMESPACE` | value from YAML | Optional Temporal namespace override; each deployment needs its own, because Temporal Schedule IDs are unique only within a namespace |
| `HARBORRAG_SCHEDULE_TASK_QUEUE` | `harborrag-schedules` | Temporal task queue the API's schedule slot worker polls; it does not keep two deployments in one namespace apart |
| `HARBORRAG_TEMPORAL_UI_URL` | unset | Base URL of the Temporal UI, used for `links.temporal` of a run |
| `HARBORRAG_GRAFANA_URL` | unset | Base URL of Grafana, used for `links.grafana` of a run |
| `HARBORRAG_LOG_LEVEL` | `INFO` | HarborRAG namespace log level |

The per-user and per-tenant capacity variables are in
[Request rates and concurrency](../../../../../docs/users/chat/limits.md#request-rates-and-concurrency).
Credentialed CORS rejects wildcard origins. Swagger and `/openapi.json` default to
disabled under `HARBORRAG_ENV=staging` and `prod` unless an operator enables them.

## OpenAPI

In development, the API serves Swagger at `http://127.0.0.1:8000/docs` and the schema at
`http://127.0.0.1:8000/openapi.json`. Export the deterministic schema without starting
the server:

```bash
uv run python -m harborrag_app.api.export_openapi > openapi.json
```

## Package boundary

```text
api/
├── app.py, router.py, settings.py, serve.py, dependencies.py
├── errors.py, middleware.py   # errors.py holds the handlers
├── auth/                 # key check, tenants and the ordered role guard
├── probes.py
├── ops.py, metrics.py    # the ops port and its Prometheus registry
├── rate_limit.py, deadline.py, capacity*.py
├── pagination.py, openapi.py, export_openapi.py
├── sse.py                # stream deadline and heartbeat
└── v1/                   # the public /v1 routes
    ├── admin/            # source types, connections, projects, schedules and settings
    ├── chat/             # chat sessions and completions
    ├── evidence/         # one passage by its evidence ID
    ├── ingestion/        # ingestion runs and the failure inbox
    ├── search/           # passage search
    └── me.py
```

The sibling `harborrag_app/operations/` package imports no web framework, so the CLI can
use it too. It holds the `Operations` port (`port.py`) and its in-process implementation
(`local/`), the role and serialization table of every operation (`contract.py`), and the
error catalog with its status and code mapping (`errors.py`, `dependency_failures.py`).
The package also holds what the routes and the commands both use: the request and
response models (`schemas/`), the `Principal` and its role check (`principal.py`), SSE
event framing (`sse.py`) and the readiness checks (`readiness.py`). The HTTP stream
deadline and heartbeat stay in this package (`sse.py`). This package imports `operations`;
`operations` never imports this one.

Each `LocalOperations` method is thin: it checks the caller's role, turns the wire request
into one application-service call and maps the result onto the response model (`Tagged`,
`Saved`, `Accepted`, an ETag or a `Location`). Existence checks, error translation,
sequencing, chat modes and filters, and `Idempotency-Key` replay run in the application
services, so the CLI and the routes get them from the same place; the one exception is the
`409` for a replayed chat body stored under an older contract, which `LocalOperations`
raises in `operations/local/chat.py`.

The application services live in `harborrag_runtime.application`, which this package
imports and which never imports it; see its
[README](../../../../../packages/harborrag-runtime/src/harborrag_runtime/application/README.md).

This package may validate and serialize HTTP messages, authenticate principals and
enforce route roles, manage the API process and its middleware, and delegate `/v1`
operations through the `Operations` port and probes and background loops through
`BaseAppService`. It must not instantiate connectors, parsers, model clients or
repositories, implement ingestion state transitions, expose Temporal SDK handles on the
wire, or return provider exception details or secrets.

Run its tests from the repository root:

```bash
uv run pytest packages/harborrag-app/tests/test_api_*.py packages/harborrag-app/tests/test_export_openapi.py
```
