# Observability runbooks

Respond to each HarborRAG alert: what it means, where to look, how to fix it and how to confirm
the fix. Every alert carries a `side` label (`online`, `offline` or `shared`), a `dashboard`
annotation naming the Grafana dashboard to open, and a link to its section here. The three
alerts on declared schedules carry no link; see [Monitor declared
runs](../../users/scheduled-ingestion.md#monitor-declared-runs). Critical alerts go to the
on-call webhook and warnings to the team webhook. Both are set in `env/.env.monitoring`; see
[Run the monitoring stack](README.md#run-the-monitoring-stack).

Every section assumes the monitoring stack is running and the services export telemetry, as
[Turn telemetry export on](README.md#turn-telemetry-export-on) describes. Thresholds shared by
alerts and dashboards are recording rules at the top of
[`deploy/prometheus/harborrag_alerts.yml`](../../../deploy/prometheus/harborrag_alerts.yml).

## Find the trace behind a red panel

Every investigation ends at a trace and its logs, using links only:

1. Open the dashboard the alert names. In its bottom band, open a row of the slowest and
   failed table, or click an exemplar dot on a latency panel.
2. In the trace, the span marked as an error is where the call failed. Store and retrieval
   spans (`retrieval.*`, `harborrag.ingestion.*`) show which backend took the time.
3. Open the trace's logs from the span. Loki shows the lines that carry the same `trace_id`.

Traces and logs hold IDs, counts and durations only. Query text, prompts, answers, document
text, titles and file names never reach them.

## MCP down

**Severity:** critical, online. The collector's probe of the MCP server's `/healthz` has not
answered 2xx for 2 minutes, or the probe stopped reporting while the collector is up. It fires
only for an MCP server that passed the probe in the last 7 days: a stack that runs without the
optional MCP server stays quiet, and an outage longer than 7 days stops firing.

1. Check the MCP container: `docker ps --filter name=harborrag-mcp`. A restarting or missing
   container is the outage.
2. Read its last logs: `scripts/deployment/mcp.sh logs`.
3. Restart it with `scripts/deployment/mcp.sh --http`. The command waits until the server is
   healthy.

**Verify:** the alert resolves within 2 minutes and the Online overview's MCP stats return.
**Escalate** when the container keeps restarting: the cause is in its startup log, often an
unreachable database.

## MCP errors

**Severity:** critical, online. More than 5% of MCP tool calls failed server-side for 10
minutes: a server error, or a tool failure with `error_code` `backend_unavailable` (a store
or model the tool could not reach) or `not_configured` (no backend for the tool). Calls that
failed for a caller or deployment reason do not count: `invalid_request`, `query_too_broad`,
`not_enabled` and `no_indexed_content`, and refused calls.

1. Open MCP and retrieval. *Failures by kind* confirms the failures are server-side, and the
   *Server-side* column of *Per-tool summary* shows which tool fails.
2. Open a failed call from *Slowest and failed calls, last hour*. The failed span names the
   cause's type, its `harborrag.error.code` and the store span that raised it.
3. If one store fails for every tool, open Stores and host and check that store's container.
4. A call refused because the permission store could not answer counts as an error, and the
   server counts it before it writes its audit record. If the audit trail fails as well, the
   error alert still fires.

**Verify:** *Error rate, 5 min* drops below 5% and the alert resolves.

## MCP slow

**Severity:** warning, online. The p95 of MCP tool calls stayed above
`harborrag:threshold:mcp_p95_seconds` (2 seconds until a baseline exists) for 15 minutes.

1. Open MCP and retrieval. The *p95* column of *Per-tool summary* names the slow tool.
2. *Mean time per retrieval step* shows whether dense embedding, the vector query or evidence
   loading grew.
3. Open Online overview's *Host memory and CPU*. A shaded ingestion run under a CPU peak means
   a sync is starving MCP on the shared host.

**Verify:** *p95 latency, 5 min* stays under the threshold. If the threshold is wrong rather
than the service, change the recording rule, not the alert.

## Empty results spike

**Severity:** warning, online. In the last hour, successful retrieval calls returned no result
at least twice as often as over the last 7 days, and more than 10% of the time. Retrieval calls
are `vector_search` calls, because the MCP server serves no graph tool in this release.

1. Open MCP and retrieval. *Empty-result rate by tool* shows which tool returns nothing.
2. Check Ingestion and schedules for a failed or partial run: a source that lost its index
   returns nothing for its queries.
3. A spike after a deploy points at the deploy; the dashboards mark each deploy.

**Verify:** *Empty-result rate, 1 h* returns to its usual level.

## LLM spend

**Severity:** warning, online. The model cost all services reported over the last 24 hours is
above `harborrag:threshold:llm_daily_budget_usd` (50 USD). Online overview's *Spend vs budget*
shows how close the spend is before the alert fires.

1. Open Chat and LLM. *Cost per day by service and model* shows whether ingestion
   (`harborrag-worker`), chat (`harborrag-api`) or search (`harborrag-mcp`) spends, and on which
   model.
2. If ingestion spends, open Ingestion and schedules: *Model cost per interval* lines the spend
   up with the runs. A forced re-sync embeds every document again; *Cost per 1k docs*
   gives the unit price.
3. If chat spends, *Tokens per day by service and model* shows whether input tokens grew, which
   means longer contexts per turn.

The cost is what the LiteLLM proxy reports from its price list, an estimate rather than the
invoice, and self-hosted models report 0.

**Verify:** the 24-hour cost falls under the budget. To change the budget, edit the recording
rule.

## Access drift out of grant

**Severity:** critical, online. In the last 5 minutes the final access check dropped at least
one search candidate as `out_of_scope`. Qdrant returned the point under the caller's scope
filter, but its document's tenant, project or source in PostgreSQL lies outside that scope:
the labels in Qdrant and in PostgreSQL disagree. The final check removed the candidate, so the
caller never saw it. A single drop fires the alert, including the first drop a service records
after it starts. Only search counts: a read by ID outside the caller's grants is answered as
not found and never fires it.

1. Open Online overview. *Final-check drops by reason*, in the *Access* row at the bottom,
   shows when the `out_of_scope` drops started and whether they go on. The API serves this
   counter on its own `/metrics`, so its drops alert without a collector; an MCP server's
   drops arrive only while it exports telemetry. The alert can also
   fire for drops recorded before a gap in monitoring, such as a collector restart or a failed
   scrape, starting 5 minutes after the gap. If the panel shows no drop, graph
   `harborrag_access_final_check_dropped_total{reason="out_of_scope"}` in Prometheus: a
   counter that stays flat across the gap means no new drop.
2. Find the requests that met the drift in Grafana's Explore, on Loki, with
   `{service_name=~"harborrag-(api|mcp|mcp-ui)"} | event="access.decision" | dropped_reason=~".*out_of_scope.*"`.
   Each line names the request's `tenant_id`, `project_id`, `key_id` and `operation`. The log
   holds no document ID, so it cannot name the drifted document.
3. Check the tenant's labels. The check writes no label. It reports the drifted points as a
   `points_mislabelled:<source_id> <count>` gap and exits `4`:

   ```bash
   uv run harborrag labels verify --tenant <tenant>
   ```

4. Copy the labels from PostgreSQL onto the points again. The backfill sets payload keys in
   place: it never embeds, and it changes no point ID and no vector.
   [Label the existing data](../../users/upgrading/2.1.0.md#label-the-existing-data) explains
   its report.

   ```bash
   uv run harborrag labels backfill --tenant <tenant>
   ```

**Verify:** `labels verify` exits `0`, and *Final-check drops by reason* shows no new
`out_of_scope` drop. The alert resolves on its own 5 minutes after the last drop, so a
resolved alert alone does not mean the drift is gone.
**Escalate** when drops go on after the verify passes, with the `trace_id` of a line from
step 2.

## Final check dropped

**Severity:** warning, online. In the last 5 minutes the final access check dropped search
candidates for a reason other than drift. The alert's `reason` label says which:

- `unknown_document`: PostgreSQL has no document for the point, or the document's project or
  source is still empty.
- `malformed`: the point has no usable document or version ID.

The third reason, `not_active`, never fires the alert: the point belongs to a version that is
not its document's active one, which is expected around every run that changes documents. Watch
it on the dashboard.

The caller never saw these candidates. As with drift, a single drop fires the alert, a gap in
monitoring can fire it again for older drops, and reads by ID never count.

1. Open MCP and retrieval, which the alert names. *Final-check drops by reason*, in its
   *Access* row at the bottom, counts the drops of the MCP server and the MCP Explorer; the
   same panel on Online overview counts every service.
2. Find the requests in Loki as in step 2 of
   [Access drift out of grant](#access-drift-out-of-grant), with the alert's reason in place
   of `out_of_scope`.
3. Act on the reason:
   - `not_active`, seen on the dashboard: HarborRAG writes a version's points before it publishes the version, and
     removes the old version's points later, as
     [Verify and publish](../architecture/data-lifecycle.md#4-verify-and-publish) describes.
     A run that changes documents therefore causes drops while it runs and until the old
     points are cleaned up. If they go on after the run, check Ingestion and schedules for
     failed or partial runs of the source.
   - `unknown_document`: the labels backfill labels documents whose project or source is
     still empty, and lists those it cannot label as `unmapped:<connection_id>`, as
     [Label the existing data](../../users/upgrading/2.1.0.md#label-the-existing-data)
     describes. Points of documents PostgreSQL no longer has, for example after a cleanup
     that stopped partway, have no removal command in this release, so each search that
     ranks one fires the alert again.
   - `malformed`: escalate with the `trace_id` of a line from step 2.

**Verify:** *Final-check drops by reason* shows no new drop for the reason, and the alert
resolves 5 minutes after the last one.

## Check access telemetry end to end

Confirm that access decisions reach Prometheus, Grafana and Loki, and that Langfuse holds no
restricted content, after you [turn telemetry export on](README.md#turn-telemetry-export-on)
for the API and the MCP server.

Each protected HTTP request that reaches its key check writes one decision record, and so
does each call of a served MCP tool. A record holds IDs, counts and durations only. A request
that runs several searches still writes one record, whose counts add up all of them. An
HTTP request refused with `429` for its key's rate limit writes one record too, with the
decision `allowed`: the limit is charged after the key check passed. A
request with a valid key whose `X-Tenant-Id` header and `tenant_id` query parameter name
different tenants is recorded with its key and no tenant. A key's request for the MCP
server's tool catalog, `GET /api/tools`, writes one record named `list_tools`. An MCP
Explorer call that is refused before a reader tool runs, for its arguments or while its
caller or tenant is found, writes one record too, named after the Explorer tool, with the
key when the caller was resolved, and counts as a call of the `unknown` tool. A call of a
tool that is not served counts as `unknown` and is audited. It writes a record, named
`unknown`, only when its caller cannot be resolved. These requests write none:

- An MCP call refused before any tool runs, because its key's rate window is full or its
  bearer token is rejected. `harborrag_mcp_auth_failures_total` counts the rejected tokens.
- An MCP request answered `503` with `Retry-After`, because too many key checks were waiting
  to check its key. The server logs *too many key checks are waiting* at WARNING.
- A catalog request with the owner token, which has no caller, and one refused with `422` for
  its `tenant_id`.
- A request cancelled before its key was checked, because it says nothing about access or
  about the permission store. One cancelled later, during its access check, is recorded as
  `unavailable`, and so is one whose access check fails with an unexpected error.

The `reason` label of `harborrag_mcp_auth_failures_total` tells its refusals apart:

| `reason` | Counts |
| --- | --- |
| `missing_token` | A request without a bearer token |
| `rejected_token` | A key that is malformed, unknown, wrong, revoked or expired |
| `verifier_error` | A key check that failed unexpectedly. The fault is the server's: look for `MCP key verification failed` and the error type in its log |
| `role_denied` | A key whose role is too low for the request |
| `tenant_denied` | A tenant, project or source outside the key's grants |

A feature closed to every role, such as a `facet.*` filter, is not counted here. That call
counts as `refused` in `harborrag_mcp_tool_calls_total`.

A record's Loki line has these fields:

| Field | Holds |
| --- | --- |
| `key_id` | The public ID of the verified key, never the key; absent when no key was verified |
| `caller_kind`, `caller_id` | Whether the key acts for a person or a service group, and which one |
| `tenant_id` | The tenant the access check let the request reach, else absent |
| `project_id` | The one project the request named, if the access check let it through, else absent |
| `transport_kind`, `operation` | `http` or `mcp`, and the route or tool name |
| `decision_code` | `allowed`, `unauthenticated`, `not_found`, `forbidden`, `tenant_required`, `unavailable` or `invalid_request` |
| `grants_count` | The number of grants the caller holds |
| `candidates_before_count` | The checked candidates: those the final check kept plus those it dropped |
| `candidates_after_count` | The candidates the final check kept |
| `dropped_count`, `dropped_reason` | The candidates it dropped, and sorted `reason:count` pairs |
| `duration_ms` | How long the request ran, from its start to its record |

`invalid_request` is a request refused for its arguments, or for a tool that is turned off.
`not_found` means the access check refused a tenant, project or source. Something else the
request did not find, such as a chat session or a passage read by ID, stays `allowed`, because
the access check had let the request through.

The line is logged at WARNING when the permission store could not answer, and at INFO
otherwise.

1. With a HarborRAG key, send `GET /v1/me` to the API and call the MCP tool `whoami` from your
   MCP client. Do each twice, a minute apart: a new series' first sample reaches Prometheus,
   but an `increase()` panel cannot show it.

   ```bash
   curl -s -H "Authorization: Bearer <harborrag-key>" http://127.0.0.1:8000/v1/me
   ```

2. In Prometheus, on port `9090`, query `harborrag_access_decisions_total`. It has one series
   per `decision`, `transport` and `operation`, here `allowed` for `http` with `me` and for
   `mcp` with `whoami`. `harborrag_access_context_duration_seconds_count` is above 0.
3. In Grafana, on port `3030`, open `/d/harborrag-online-overview` and
   `/d/harborrag-mcp-retrieval`. *Access decisions*, in the *Access* row at the bottom of each,
   shows the `allowed` decisions. On MCP and retrieval it counts MCP calls only.
4. In Grafana's Explore, on Loki, run
   `{service_name=~"harborrag-(api|mcp|mcp-ui)"} | event="access.decision"`. Each request has
   one line, with `key_id` and the fields above. `harborrag-mcp-ui` is the MCP Explorer. A line
   with a `dropped_fields` field means the log helper refused a field name: report it.
5. Langfuse receives model calls only when the service's env file sets
   `HARBORRAG_LANGFUSE_ENABLED=true` and `env/.env.models` holds the `LANGFUSE_*` keys. On a
   stack loaded with the access-control canary corpus, whose tenant IDs and document markers
   start with `CANARY-`, search Langfuse's traces for `CANARY-`: nothing matches. The shipped
   model catalogs send no prompt or answer (`log_inputs` and `log_outputs` are false), and
   tenant and user IDs arrive hashed. Chat observations carry the caller's `key_id` in their
   metadata.

**Verify:** each request shows once in Prometheus, in the Grafana *Access* rows and in Loki,
and Langfuse finds no `CANARY-` text.

## Host resources

**Severity:** critical, shared. Host memory is above 90%, or a real filesystem is more than
85% full, for 5 minutes. The `resource` label says which.

1. Open Stores and host. *Memory per container* names the container that grew.
2. For disk, check the monitoring stack's own volumes as well: Prometheus keeps 30 days,
   Loki 14 and Tempo 7.

**Verify:** the gauges in *Is it healthy now* fall under the alert levels.
**Escalate** when the host keeps running out: move the monitoring stack to a separate host.

## Source freshness unknown

**Severity:** warning, shared. For 10 minutes, no API replica has refreshed the source gauges
in the last 5 minutes, or none reports them at all while the API is up. The API computes
these gauges from the run history in PostgreSQL. While they are stale, Ingestion and
schedules' source panels show old values and the *Source run failed* and *Source run not
started* alerts cannot fire.

1. In Prometheus, check that the `harborrag-api` target is up. A down target or a failed
   scrape is covered in [If the API scrape fails](README.md#if-the-api-scrape-fails).
2. Open Stores and host and check PostgreSQL: the refresh reads the control database.
3. Find the failed refreshes in Grafana's Explore, on Loki, with
   `{service_name="harborrag-api"} | event="observability.source_metrics_refresh_failed"`.
   Each line names the error type; `error_code="timeout"` means the read of the run history
   timed out.

**Verify:** `time() - max(harborrag_ingestion_source_state_refresh_timestamp_seconds)` stays
under 300 in Prometheus and the alert resolves.

## Index partial failures

**Severity:** warning, offline. Failed vector or graph write attempts exceeded 1% of the
documents admitted in the last hour. A document whose other index succeeded stays findable,
so this is a warning, not a failed document.

1. Open Ingestion and schedules. *Partial index failures* shows whether `qdrant_write`
   (vector) or `falkordb_write` (graph) fails.
2. Open the *Failed documents* logs and follow a line to its trace.
3. Check the failing store in Stores and host.

**Verify:** no new failed write attempts appear after the store recovers.

## Sync missed or stale

**Severity:** warning, offline. A schedule that is not paused has completed no run for longer
than it should take. The alert names the window it used, which follows the longest gap between
the schedule's own runs:

| Longest gap between runs | Window |
|---|---|
| Up to a day | 26 hours |
| Up to 3 days, such as weekday nights | 74 hours |
| Up to a week | 8 days |

A schedule that is new or was just resumed gets a whole window to complete its first run. A
schedule that runs less than weekly never raises this alert, so check a monthly one yourself.

1. Open Ingestion and schedules. *Source runs* shows whether runs failed, kept running or
   never started.
2. A run that never started points at a busy worker: check *Temporal pickup delay per task
   queue*. A stopped worker raises [Ingestion worker down](#ingestion-worker-down) instead.
3. Runs that fail point at the connector: check *Connector errors and 429s*.

**Verify:** the schedule completes a run and the alert resolves.

## Source run failed

**Severity:** warning, offline. A source's latest run failed, and no newer run has replaced it
for 10 minutes. The alert names the tenant, source scope and connector type. It covers every
run, scheduled, started by hand or a backfill, and stays until the next run of the same
connection or until the connection is deleted.

1. Open Ingestion and schedules. *Last sync per source and tenant* shows how long the source
   has gone without a completed run, and *Source runs* shows whether its earlier runs failed
   too.
2. In the *Failed documents* logs, the run's `ingestion.source_failed` line names the error
   type and the stage that failed. Open its trace from the line.
3. A connector failure shows in *Connector errors and 429s*; a store failure in Stores and
   host.

**Verify:** the source's next run completes and the alert resolves.

## Source run not started

**Severity:** warning, offline. A source's latest run has been pending for 30 minutes: it was
submitted, but no worker picked it up.

1. Check that the worker runs: `docker ps --filter name=temporal-worker`.
2. Open Ingestion and schedules. *Temporal pickup delay per task queue* and *Activity slots in
   use per task queue* show whether the worker is busy with other runs; if so, follow
   [Temporal backlog](#temporal-backlog).
3. Open the *Temporal: workflows* link and find the source's workflow to see whether it was
   scheduled at all.

**Verify:** *Source runs* shows the source running, and the alert resolves.

## Ingestion worker down

**Severity:** warning, offline. Prometheus has not reached the ingestion worker's metrics for 5
minutes, and it did in the last 7 days. No ingestion runs while the worker is down. The worker
reports the data behind the sync, schedule and backlog alerts, so they stay silent meanwhile.

1. Check the container: `docker ps --all --filter name=temporal-worker`.
2. If it stopped or keeps restarting, read why with `docker logs` and the container's name. The
   worker does not start when it cannot reach Temporal or its stores.
3. If it runs, the metrics port is the problem: Prometheus scrapes `temporal-worker:9464` and
   shows the error under *Status > Target health*.

Temporal keeps the runs that were waiting, and the worker takes them up when it is back. A
schedule whose runs fell due while Temporal itself was down catches up only within its
`catchup_window_seconds`.

**Verify:** the target is up again and *Source runs* shows runs starting.

## Temporal backlog

**Severity:** warning, offline. On one task queue, the p95 time activities waited for a free
worker slot stayed above `harborrag:threshold:temporal_pickup_p95_seconds` (120 seconds) for 30
minutes. The worker records this wait, so a stopped worker never triggers the alert; [Ingestion
worker down](#ingestion-worker-down) catches that case. To check the workers, run
`docker ps --filter name=temporal-worker`.

1. Open Ingestion and schedules. *Temporal pickup delay per task queue* names the queue.
2. *Activity slots in use per task queue* shows whether its slots stay at the dashed line,
   `worker.max_concurrent_activities` in `config/temporal.yaml`.
3. If the slots are full and Online overview's *Host memory and CPU* shows free CPU, give the
   worker more capacity: raise `HARBORRAG_TEMPORAL_WORKER_REPLICAS` in `env/.env.temporal`, or
   raise `worker.max_concurrent_activities` and restart the worker as in 
   [Edit the configuration](../../../deploy/temporal/README.md#edit-the-configuration). If the CPU is
   busy too, the host is the limit: spread the schedules out instead.

**Verify:** the pickup delay falls back to seconds and the alert resolves.
