# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.0.1] - 2026-12-29

**Upgrading from 2.0.0?** Back up the control database and stop the 2.0.0 workers. Start one
API replica, wait for `/readyz`, then start the workers and the MCP server. Give each
deployment its own Temporal namespace. Follow the
[upgrade guide](docs/users/upgrading/2.0.1.md).

### Added

#### harborrag-app

- Manage ingestion schedules with `harborrag schedules`. Use `get --etag-only` and `update --if-match` to protect changes against concurrent edits. [#176](https://github.com/cbtw-apac/HarborRAG/pull/176)
- Run a connection's ingestion on an interval or a cron timetable with `/v1/admin/schedules`. Create, update, pause, resume and delete schedules, and read each schedule's recent slots. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146) [#148](https://github.com/cbtw-apac/HarborRAG/pull/148)
- Filter ingestions by `trigger` and `schedule_id`, and connections by `scheduled`. Each connection shows its `next_run_at`. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- Read each document's `title`, such as its file name, page title or issue summary, in the failure inbox and in an ingestion's documents, and find failures by title with `q`. Files from SharePoint, GitHub and local folders have no title in ingestions run before the upgrade. `document_ref` stays the source's own ID. [#221](https://github.com/cbtw-apac/HarborRAG/pull/221)
- Count the schedule slots each API replica records with `harborrag_schedule_slots_total` on the ops-port `/metrics`. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- Read why a run stopped on a blocked address in its new `error_message`, which names the host and `HARBORRAG_CONNECTOR_ALLOWED_HOSTS`. It is `null` for every other failure. [#215](https://github.com/cbtw-apac/HarborRAG/pull/215)
- Chat citations carry `document_kind`, `document_version_id`, `source_item_id` and `section_path`. [#197](https://github.com/cbtw-apac/HarborRAG/pull/197)

#### harborrag-adapters

- Migration `0050` adds the `schedules` and `schedule_slots` tables without locking existing tables. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- Confluence chunks carry the page's owner and contributors as `page_owner` and `page_contributors`. The owner is read from Confluence Cloud only. The next run reads each page again. [#216](https://github.com/cbtw-apac/HarborRAG/pull/216) [#222](https://github.com/cbtw-apac/HarborRAG/pull/222)

#### harborrag-runtime

- The API runs the schedule worker on the `harborrag-schedules` task queue, and each schedule fires through a Temporal Schedule. Scheduling is on by default; pause it or set its limits with the `schedules.*` runtime settings. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146) [#148](https://github.com/cbtw-apac/HarborRAG/pull/148)
- The Temporal UI's Current Details say when HarborRAG is cancelling a source run and, with `workflow.native_pause` off, when it paused one and how to resume it. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- The API, the worker and the MCP server export traces, metrics and logs over OTLP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. [#157](https://github.com/cbtw-apac/HarborRAG/pull/157)

#### harborrag-mcp-server

- Cite and group chunks using the [document reference](docs/users/detailed-guides/mcp-server/README.md#document-references) returned by `vector_search`, `fetch_evidence` and `get_document_context`. Clients with strict result schemas should accept the nullable `document` field. [#211](https://github.com/cbtw-apac/HarborRAG/pull/211)
- A failed tool call names its cause with an [error code](docs/users/detailed-guides/mcp-server/README.md#when-a-tool-call-fails), such as `no_indexed_content` or `backend_unavailable`. [#157](https://github.com/cbtw-apac/HarborRAG/pull/157)

#### Deployment

- The optional [monitoring stack](docs/developers/deployment/README.md#run-the-monitoring-stack) adds an OpenTelemetry collector, Tempo, Alertmanager and exporters, with five Grafana dashboards, alert rules and [runbooks](docs/developers/deployment/observability-runbooks.md). Run `scripts/deployment/observability.sh bootstrap` before you start it again, because it now needs `HARBORRAG_MONITOR_PASSWORD`. [#157](https://github.com/cbtw-apac/HarborRAG/pull/157)

### Changed

#### Deployment

- **Breaking.** `dev.sh` skips the local source mount when the configured folder is missing or unset. Existing checkouts that relied on the fallback need `LOCAL_SOURCE_PATH=./docs` in `env/.env.connector`. New checkouts set it explicitly. The local connector refuses to scan an empty mounted root. See the [upgrade steps](docs/users/upgrading/2.0.1.md#1-before-you-upgrade). [#200](https://github.com/cbtw-apac/HarborRAG/pull/200)

#### harborrag-app

- **Breaking.** Configure PDF parsing, page limits and OCR in the shared parser catalog. See the [upgrade steps](docs/users/upgrading/2.0.1.md#parser-settings) for existing settings and runs. [#208](https://github.com/cbtw-apac/HarborRAG/pull/208)
- Ingestions started by a schedule report `triggered_by.principal_type` `schedule`. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- A request with a method the route does not support answers `405` with the code `method_not_allowed` instead of `not_found`. [#159](https://github.com/cbtw-apac/HarborRAG/pull/159)
- **Breaking.** A `GET /v1/admin/ingestions` cursor issued before the upgrade is refused once with `422 validation_error`. Request the first page again. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- **Breaking.** `POST /v1/chat/completions` with `stream: true` sends `run.started`, `message.delta`, `retrieval.results`, `citation`, `usage` and `run.completed`, replacing the 2.0.0 `response.started`, `response.output_text.delta` and `response.completed` names that release documented as provisional. A turn that fails, or outlives the server's stream deadline, once frames are already on the wire ends with one in-band `error` event instead of a truncated body. [#197](https://github.com/cbtw-apac/HarborRAG/pull/197)
- A marker in a chat answer that looks like a citation but names no retrieved passage, such as an invented `[9]`, is removed and counted in `usage.citations_dropped`. 2.0.0 left it in the text. A bracket with the number 0, such as `[0, 1]`, is never a citation and stays. [#157](https://github.com/cbtw-apac/HarborRAG/pull/157) [#256](https://github.com/cbtw-apac/HarborRAG/pull/256)

#### harborrag-mcp-server

- `get_document_context` returns only evidence chunks, each with its `record_kind`. Before, it mixed in routing chunks, which repeated the `ordinal` of evidence chunks. [#145](https://github.com/cbtw-apac/HarborRAG/pull/145)
- `graph_path_search` answers `start_node_not_found`, `end_node_not_found` or `both_nodes_not_found` when a node does not exist, instead of `no_path_within_bounds`. [#160](https://github.com/cbtw-apac/HarborRAG/pull/160)

#### harborrag-runtime

- **Breaking.** A worker refuses a run prepared with a different parser, chunking or embedding configuration from its own, with the error type `processing_profile_mismatch`. This includes runs submitted before the upgrade. Processes with custom chunking must [pass the same settings](docs/users/upgrading/2.0.1.md#1-before-you-upgrade) as the workers. [#222](https://github.com/cbtw-apac/HarborRAG/pull/222)

#### harborrag-core

- Custom `TopologySearchPort` implementations must add `readable_document_ids` for attachment parent visibility. Content reads still require an active version. [#211](https://github.com/cbtw-apac/HarborRAG/pull/211)
- **Breaking.** `ConnectionRepositoryPort.list` takes `scheduled`, and `LeaseRepositoryPort` gains `release`. Custom implementations must add them. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- **Breaking.** `ReindexJobPort.stale_active_document_ids` takes `after_document_id`. Custom implementations must add it. [#257](https://github.com/cbtw-apac/HarborRAG/pull/257)

#### clients/typescript

- `ChatStreamEvent` adds every event the server now sends: `run.started`, `retrieval.results`, `message.delta`, `citation`, `usage` and `run.completed`; `retrieval.results` and `citation` carry `ChatCitation`, `usage` carries `ChatUsage`. Previously only `response.started`, `response.output_text.delta` and `response.completed` reached the caller, the rest silently skipped. For this release only, `streamChat` also still emits each renamed event's 2.0.0 name (`response.started`, `response.output_text.delta`, `response.completed`) right after it, with the same data, so existing code keeps working; the first deprecated event logs one console warning per process. A future release removes the deprecated names, documented there as **Breaking.**. [#197](https://github.com/cbtw-apac/HarborRAG/pull/197)

### Fixed

#### Deployment

- `dev.sh bootstrap` no longer writes `HARBORRAG_LOCAL_SOURCE_ROOT=/data/sources` to `env/.env.database`. Only the CLI on the host read the line, and it refused every `local_file` connection to a folder on that machine. Existing checkouts need to [delete the line](docs/users/upgrading/2.0.1.md#1-before-you-upgrade). [#276](https://github.com/cbtw-apac/HarborRAG/pull/276)

#### harborrag-app

- Cancelling an ingestion cancels its documents in flight, so the run reaches `cancelled` within seconds. Run `retry-failures` to process those documents again. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- Cancelling a queued run whose workflow never started records it as `cancelled` instead of answering `503`. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- Starting an ingestion right after the previous run ended no longer answers `409 already_running`. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- Starting an ingestion while Temporal is unreachable leaves the run `queued` instead of answering `503`. It starts once Temporal is back, or fails with `dependency_unavailable` after 30 minutes. `HARBORRAG_INGESTION_SUBMISSION_TIMEOUT_SECONDS` changes that limit. [#159](https://github.com/cbtw-apac/HarborRAG/pull/159)
- Reading a run that was terminated in Temporal records it as `cancelled`. Before, it stayed `running`. [#204](https://github.com/cbtw-apac/HarborRAG/pull/204)
- `GET /v1/admin/ingestions/{ingestion_id}` and `harborrag ingestions get` show a run paused in the Temporal UI as `paused` instead of `running`. Resuming it unpauses it, also while it is still queued, and pausing it again answers `409 invalid_state`. [Listing runs](docs/users/connections.md#get-v1adminingestionsingestion_id) keeps the stored status. [#248](https://github.com/cbtw-apac/HarborRAG/pull/248)
- `status=deleting` lists the connections being removed, and ingestion listings keep the runs of a deleted connection. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- Deleting a connection, or a project with `cascade=true`, removes its schedules first. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- `retry-failures` answers `409 invalid_state` for a run processed with a different parser, chunking or embedding configuration, which includes every run from before the upgrade. It was accepted and then failed every document again. Start a new ingestion of the connection instead. [#258](https://github.com/cbtw-apac/HarborRAG/pull/258)

#### harborrag-adapters

- Confluence Cloud is read through Atlassian's v2 API. 2.0.0 uses v1 content endpoints that Atlassian has retired and that now answer `410 Gone`, so its Confluence Cloud ingestions fail. [#242](https://github.com/cbtw-apac/HarborRAG/pull/242)
- A model `api_base` on `host.docker.internal`, `gateway.docker.internal`, `host.lima.internal` or `host.containers.internal` may use plain HTTP, as one on `localhost` may, so a worker in a container reaches Ollama on the developer's machine without turning off `security.require_https_for_remote_endpoints`. The error for another plain-HTTP endpoint names that setting and `security.allowed_base_url_hosts`. [#173](https://github.com/cbtw-apac/HarborRAG/pull/173)
- `dev.sh sharepoint-login --tenant <id>` signs the worker in for a SharePoint device-code connection in a tenant other than `DEFAULT`. Before, the worker's sign-in was always stored for `DEFAULT`, so ingestion of such a connection failed. When no sign-in is found, the error names the connection's tenant and the command to run. [#213](https://github.com/cbtw-apac/HarborRAG/pull/213)
- An incremental ingestion reads a Confluence Cloud page again when only its owner changed. The first run after the upgrade reads each page with an owner once. Stop pre-2.0.1 workers first, because they cannot read a run plan that names an owner. [#257](https://github.com/cbtw-apac/HarborRAG/pull/257)
- Code blocks on Confluence pages and in comments are indexed. Pages read in storage format, which is every Cloud page since the move to the v2 API and every Data Center page, lost the text of `code` and `noformat` macros, including those inside table cells, and the custom text of links. The next incremental run reads each page again. [#261](https://github.com/cbtw-apac/HarborRAG/pull/261)
- Rows with accents in a CSV file that Excel saved as Windows-1252 are indexed. They were skipped, because only UTF-8 was read. The document carries a warning. Hungarian, Romanian and very short Central European or Baltic files can be taken for Windows-1252 and get some wrong letters, so save CSV files as UTF-8 where you can. [#253](https://github.com/cbtw-apac/HarborRAG/pull/253)
- A spreadsheet whose name hides its real format, such as an Excel workbook named `.csv`, is read as what it is. A line break inside a CSV or Excel cell no longer splits its row. [#253](https://github.com/cbtw-apac/HarborRAG/pull/253)
- A Confluence page with a link or a macro title such as `https://[Draft]/notes` is indexed. The invalid address failed the whole page. [#271](https://github.com/cbtw-apac/HarborRAG/pull/271)
- A link to a Confluence Data Center page names the page by its ID (`/pages/viewpage.action?pageId=...`) instead of its title. It opens a page with a slash in its title, such as "CI/CD guide", and keeps working after a rename. The next run reads each Data Center page again to update its link. [#269](https://github.com/cbtw-apac/HarborRAG/pull/269)
- A Jira cascading select field, such as a country and its city, is indexed with both levels. Only the first was read, so a search or a `fields.*` filter on the second found nothing. The first run after the upgrade reprocesses each issue. Stop pre-2.0.1 workers first, because they still drop the second level. [#274](https://github.com/cbtw-apac/HarborRAG/pull/274)
- Jira and Confluence attachments left out by `allowed_extensions` or the size limit count in `counters.skipped`. Before, they were dropped without a trace. [#254](https://github.com/cbtw-apac/HarborRAG/pull/254)
- A link to a GitHub file on a branch with a special character in its name, such as `fix#12`, opens that file. [#259](https://github.com/cbtw-apac/HarborRAG/pull/259)

#### harborrag-runtime

- A chat citation keeps the part of a link that names the page, so a citation of a SharePoint Office file opens that file. Before, chat dropped every query parameter, including the `sourcedoc` that names the file. [#269](https://github.com/cbtw-apac/HarborRAG/pull/269)
- The development Compose API refreshes [environment-backed connector settings](docs/users/connections.md#refresh-imported-connections) at startup. It preserves existing filters when a mapped list is empty and skips entries assigned to a different project. [#218](https://github.com/cbtw-apac/HarborRAG/pull/218)
- A graceful cancel during discovery stops it within about a minute instead of waiting for discovery to end. [#146](https://github.com/cbtw-apac/HarborRAG/pull/146)
- Ingestion stops without retrying when a worker finds an unset or blank environment secret (`env_secret_unavailable`), a missing stored secret or an unconfigured secret resolver (`secret_unavailable`). The worker logs [`connections.env_secret_unavailable`](docs/users/connections.md#secrets) with the reason and an approved connector variable name or `hidden` for custom names. API connection tests do not emit this warning. Update alert rules that match on `envsecretunavailableerror` or `secretunavailableerror`. [#217](https://github.com/cbtw-apac/HarborRAG/pull/217)
- The `harborrag.reindex` workflow skips Confluence pages stored without contributors, and documents stored under a legacy ID, without counting them toward `limit`. Enough of them used to keep every other document from being reindexed. [#257](https://github.com/cbtw-apac/HarborRAG/pull/257)

### Security

#### harborrag-app

- The API answers `422 validation_error` to an `X-Tenant-Id` that no store accepts as a tenant ID, such as `*` or one with a slash or a space. Before, a credential that holds every tenant could send one. [#249](https://github.com/cbtw-apac/HarborRAG/pull/249)
- CLI tables and chat answers no longer pass control characters on to the terminal, so a document title or citation from a source cannot send it escape codes. [#221](https://github.com/cbtw-apac/HarborRAG/pull/221)

#### harborrag-mcp-server

- `--local-stack-root` and `--env-file` no longer put the Postgres owner and MinIO root credentials or `HARBORRAG_SECRETS_ENCRYPTION_KEY` in the server's environment. The server never used them. A value exported in the shell that starts it is kept. [#249](https://github.com/cbtw-apac/HarborRAG/pull/249)
- The audit log records a Tool Playground call refused because the token does not hold its tenant, as it already did for MCP clients. Both records now name the tenant the call asked for. [#249](https://github.com/cbtw-apac/HarborRAG/pull/249)

#### harborrag-adapters

- **Breaking.** SharePoint refuses a connection whose `site_id` and `site_url` (or `hostname` and `site_path`) name different sites. Its connection test fails and its ingestion stops at discovery, with or without `allowed_sites`. Before, such a connection read the `site_id` site and labelled it with the `site_url` host. Set only one of them, or make both name the same site. [#162](https://github.com/cbtw-apac/HarborRAG/pull/162)
- The target of a Confluence link, and a URL in the title of a macro, expand, panel or tab, are stored without the user name and password in a URL such as `https://user:password@host/path`. A URL in such a title always loses its query too. Page text that shows a URL is still indexed as written. The next incremental run reads each page again. [#271](https://github.com/cbtw-apac/HarborRAG/pull/271)
- Model telemetry and the configuration printed by `python -m harborrag_adapters.models render` hide `private_key`, `passwd`, `x-api-key` and camel-case names such as `accessToken` and `privateKey`. Before, these values passed through. [#271](https://github.com/cbtw-apac/HarborRAG/pull/271)
- The locked `transformers` moves to 5.25.1, which fixes CVE-2026-145808 in `transformers serve`. HarborRAG installs it only through the Docling PDF extras and never runs that command. The fix needs `huggingface-hub` 2.x, so the `llm` extra now requires `litellm>=1.110.0,<1.111` and the locked Docling moves to 2.159.2. [#275](https://github.com/cbtw-apac/HarborRAG/pull/275)
- Docling and MinerU do not download compiled kernels from the Hugging Face Hub when they load a model, which `transformers` does by default from 5.25. Set `USE_HUB_KERNELS=YES` in the worker's environment to allow it. [#275](https://github.com/cbtw-apac/HarborRAG/pull/275)
- The lock file moves `pypdf` to 7.2.0 (CVE-2026-150312), `mako` to 1.4.2 (CVE-2026-102991) and `ujson` to 6.0.0 (CVE-2026-145573). [#246](https://github.com/cbtw-apac/HarborRAG/pull/246) [#252](https://github.com/cbtw-apac/HarborRAG/pull/252)

#### Deployment

- **Breaking.** Migration `0051` lets the MCP server's PostgreSQL login read only an explicit list of tables, and the MCP server refuses to start while it can read any other. The migrating role needs `CREATEROLE`. Run the migration before deploying the new MCP server. [#157](https://github.com/cbtw-apac/HarborRAG/pull/157)

### Known limitations

A cancelled document can keep writing until its next heartbeat; retrieval never returns what it
leaves behind. The failure inbox's `project_id` and `connection_ref` filters find nothing for a
deleted connection.

## [2.0.0] - 2026-12-03

**Upgrading from 2.0.0a2?** Back up the control database before starting the new API.
Some migrations delete data that a downgrade cannot restore. Start one API process, wait
for `/readyz`, then start the workers, provision MCP reader accounts, and re-ingest each
connection in `force` mode. Check the renamed CLI commands before restarting automation.
`harborrag-memory` is no longer published: uninstall it before you install 2.0.0. Follow the
[upgrade checklist](docs/users/upgrading/2.0.0.md).

### Added

#### harborrag-app

- Manage projects, connections, ingestions, failed documents, and settings from the CLI using the same names and response formats as the HTTP API. [#133](https://github.com/cbtw-apac/HarborRAG/pull/133)
- Track an ingestion through a resumable event stream and retry failed documents from the failure inbox. [#114](https://github.com/cbtw-apac/HarborRAG/pull/114)
- Inspect and change runtime settings over HTTP or with `harborrag settings`. Changes are stored in PostgreSQL, and each ingestion records which settings revision it used. [#114](https://github.com/cbtw-apac/HarborRAG/pull/114) [#133](https://github.com/cbtw-apac/HarborRAG/pull/133)
- Set file type and size limits, OCR languages, chunk overlap, embedding batch size, and ingestion retry limits without editing worker configuration. [#142](https://github.com/cbtw-apac/HarborRAG/pull/142)
- An ingestion's `stages` lists the five pipeline stages (`capture`, `interpret`, `commit`, `derive`, `publish`) with how many documents finished each stage, how many failed in it, and the total. [#156](https://github.com/cbtw-apac/HarborRAG/pull/156)

#### harborrag-adapters

- Split oversized Markdown at headings and fences, prose at sentence boundaries, and code at syntax boundaries. Code chunks retain indentation and language information. [#108](https://github.com/cbtw-apac/HarborRAG/pull/108)

#### harborrag-engine

- Filter SharePoint search results by creation and update time after re-ingestion. [#121](https://github.com/cbtw-apac/HarborRAG/pull/121)
- Rerank passages before chat answers a question. Configure a rerank model and enable `retrieval.rerank` for the tenant or project. [#115](https://github.com/cbtw-apac/HarborRAG/pull/115)

#### harborrag-mcp-server

- Run `harborrag-mcp --preflight` to check backend connections before opening a client. The HTTP launcher reports missing settings and stops a server that fails its health check. [#137](https://github.com/cbtw-apac/HarborRAG/pull/137)

#### harborrag-runtime

- Set `HARBORRAG_CORPUS_SHARED_TENANT_ID=*` to share every tenant's corpus under `tenant_shared`, so an MCP tool call, chat request, or CLI `--tenant` reads the whole published corpus of the tenant it names. The API and MCP env templates set `*`; the code default stays `source_acl`, and which tenants a credential may name is unchanged. A shared tenant ID that is neither `*` nor a valid tenant ID stops startup instead of matching no tenant. [Corpus mode setup](docs/users/upgrading/2.0.0.md#set-the-corpus-mode-for-chat) · [#155](https://github.com/cbtw-apac/HarborRAG/pull/155)

#### Documentation

- Added [MCP client setup](docs/users/detailed-guides/mcp-server/clients.md) for Claude Desktop, Claude Code, Cursor, VS Code, Codex, Zed, and Gemini CLI, with examples for local stdio and Streamable HTTP.

### Fixed

#### harborrag-adapters

- Confluence pages list each attachment once when the page body and attachment list refer to the same file. [#129](https://github.com/cbtw-apac/HarborRAG/pull/129)
- Local files, GitHub paths, and SharePoint folders with significant spaces retain their names. Files whose names differ only in Unicode normalization remain separate documents. [#138](https://github.com/cbtw-apac/HarborRAG/pull/138) [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- Local file metadata includes creation and modification times. Reading a file no longer triggers a new version just because its access time changed. [#116](https://github.com/cbtw-apac/HarborRAG/pull/116) [#128](https://github.com/cbtw-apac/HarborRAG/pull/128) [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- Selecting a parser for one format preserves the other formats in its family. Invalid parser settings now stop API and worker startup and identify what to fix. [#119](https://github.com/cbtw-apac/HarborRAG/pull/119) [#132](https://github.com/cbtw-apac/HarborRAG/pull/132)
- Tables in Word, PowerPoint, HTML, EPUB, and Jira content retain their rows and columns as Markdown. Retrieval tools report the stored chunk kind. [#144](https://github.com/cbtw-apac/HarborRAG/pull/144)

#### harborrag-app

- An unchanged project update preserves its version and ETag and leaves the activity feed unchanged. [#125](https://github.com/cbtw-apac/HarborRAG/pull/125)
- Files excluded by extension appear in ingestion discovery and skip counts. [#136](https://github.com/cbtw-apac/HarborRAG/pull/136)

#### harborrag-engine

- Metadata-only edits update search filters and reuse existing vectors. An unchanged document records the latest source change key so subsequent runs can skip it. [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- Semantic and graph retrieval work with larger collections. Graph tools can search readable source scopes when a reader has access to more than 10,000 documents. [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)

#### harborrag-runtime

- A new source run can show `Paused` or `Canceled` in Temporal as well as HarborRAG. Native pause requires `workflow.native_pause`, Temporal Server 1.32.2+, and Python SDK 1.37+. Use the HarborRAG CLI or API to control the run. [#147](https://github.com/cbtw-apac/HarborRAG/pull/147)
- With `workflow.native_pause` on, pausing an ingestion also natively pauses its running batch, so Temporal shows `harborrag.source_batch` as `Paused` along with `harborrag.source_ingestion`. Unpausing the ingestion in the Temporal UI resumes its active batch and lets the source workflow complete. [#153](https://github.com/cbtw-apac/HarborRAG/pull/153) [#158](https://github.com/cbtw-apac/HarborRAG/pull/158)
- Cancellation during discovery, document processing, or retry preserves run status and counters. Scheduled runs skip a connection that already has an active or paused run. [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- Document retries now heartbeat. Upgrade workers serving `harborrag-io` before or alongside workers serving `harborrag-transform` so retries can finish. [Worker upgrade order](docs/users/upgrading/2.0.0.md#upgrade-the-services-in-order) · [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- Startup reports both schema revisions if a newer build has already migrated the control database. [#109](https://github.com/cbtw-apac/HarborRAG/pull/109)

### Changed

#### harborrag-app

- **Breaking.** Replace `source` and `ingest` commands with `connections` and `ingestions`. Pass `PROJECT_ID/CONNECTION_ID` and use `-o json` for machine-readable output. Update scripts that read the old JSON envelope or exit codes. [CLI migration guide](docs/users/upgrading/2.0.0.md#update-scripts-for-cli-v200) · [#133](https://github.com/cbtw-apac/HarborRAG/pull/133)
- **Breaking.** Chat completions accept `message`, return numbered citations and usage, and create a one-off answer when `session_id` is omitted. Chat sessions and ingestion routes also have new response and event formats. [HTTP client changes](docs/users/upgrading/2.0.0-reference.md#http-api-changes) · [#114](https://github.com/cbtw-apac/HarborRAG/pull/114)
- **Breaking.** `auth keys create` and `auth keys revoke --owner` require an explicit tenant. Automation that issues or revokes reader keys must pass `--tenant`. [#133](https://github.com/cbtw-apac/HarborRAG/pull/133)

#### harborrag-engine

- **Breaking.** Replace `updated_at` with `last_modified` in saved search filters and evidence consumers. [Evidence filter changes](docs/users/upgrading/2.0.0.md#evidence-filters) · [#143](https://github.com/cbtw-apac/HarborRAG/pull/143)

#### harborrag-runtime

- Connections are stored in the control database. Fresh installations import the example YAML once. Edit connections through the API or CLI after startup. [#107](https://github.com/cbtw-apac/HarborRAG/pull/107) [#111](https://github.com/cbtw-apac/HarborRAG/pull/111) [#112](https://github.com/cbtw-apac/HarborRAG/pull/112)
- **Breaking.** Configuration files moved into domain directories. Model credentials are set per model family, and the API, workers, and CLI now share `HARBORRAG_TENANT_ID`. [Configuration checklist](docs/users/upgrading/2.0.0.md#update-the-configuration) · [#114](https://github.com/cbtw-apac/HarborRAG/pull/114) [#133](https://github.com/cbtw-apac/HarborRAG/pull/133) [#137](https://github.com/cbtw-apac/HarborRAG/pull/137)
- **Breaking.** Ingestion requires the code grammars included with the worker image and the `local` and `production` extras. Custom installations need them before the next run. [#108](https://github.com/cbtw-apac/HarborRAG/pull/108)
- **Breaking.** Update custom integrations for the new Python import paths, service methods, and logger names. [Python and logging changes](docs/users/upgrading/2.0.0-reference.md#python-import-paths-and-service-methods) · [#133](https://github.com/cbtw-apac/HarborRAG/pull/133) [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- **Breaking.** Review each connection’s file-type allowlist before its first full sync. Files outside the new defaults can leave the index. [Connection upgrade steps](docs/users/upgrading/2.0.0-reference.md#connections) · [#107](https://github.com/cbtw-apac/HarborRAG/pull/107)
- **Breaking.** SharePoint rejects a page size above 100. Set older connections that use 200 to 100 or less before their next sync. [#135](https://github.com/cbtw-apac/HarborRAG/pull/135)

#### Deployment

- `scripts/deployment/dev.sh up` and `dev.sh api` create or refresh the MCP server's read-only PostgreSQL and MinIO accounts once the API is healthy, including after an upgrade or `dev.sh down --volumes`. If that step fails, the start prints a warning and continues; run `dev.sh mcp-access` to retry it. `dev.sh up` starts the API, which runs the migrations, before the workers. [#152](https://github.com/cbtw-apac/HarborRAG/pull/152)
- The API migrates legacy source rows into connections and removes retired agent data. Check database lock requirements and take a backup before migration. [Migration table](docs/users/upgrading/2.0.0.md#control-database-migrations) · [#111](https://github.com/cbtw-apac/HarborRAG/pull/111) [#130](https://github.com/cbtw-apac/HarborRAG/pull/130) [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- The documentation dispatch workflow can notify a downstream documentation repository on a main-branch documentation change or a HarborRAG release. [#127](https://github.com/cbtw-apac/HarborRAG/pull/127)
- MCP containers join the local data network and publish HTTP on loopback. Docker Desktop users can run them without enabling host networking. [#137](https://github.com/cbtw-apac/HarborRAG/pull/137)
- **Breaking.** If Qdrant uses a nondefault HTTP port and gRPC is preferred, set `HARBORRAG_QDRANT_GRPC_PORT` explicitly. [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)

#### Documentation

- The [Quick Start](docs/getting-started/quick-start.md) walks from a local checkout to a cited answer. The [MCP guide](docs/users/detailed-guides/mcp-server/setup-and-integration.md) and [upgrade guide](docs/users/upgrading/README.md) now link to separate client, configuration, and operations instructions.
- Clarified model and connector setup, Docker Desktop use, and MCP search filters. [#110](https://github.com/cbtw-apac/HarborRAG/pull/110) [#118](https://github.com/cbtw-apac/HarborRAG/pull/118)

### Removed

#### harborrag-app

- **Breaking.** `harborrag init`, `harborrag retrieve`, and `harborrag topology` are retired. Run new installations from a checkout, and use MCP search or `harborrag chat` for retrieval. Existing projects with a `harborrag.yaml` still work. [#133](https://github.com/cbtw-apac/HarborRAG/pull/133)

#### harborrag-memory

- **Breaking.** `harborrag-memory` is no longer published, and the `memory` extra of `harborrag` is gone. The conversation history it kept for chat (messages, titles, turn locks, usage records, the conversation directory, administration and erasure) ships in `harborrag-runtime` as `harborrag_runtime.memory`. Replace `harborrag_memory.<module>` imports with `harborrag_runtime.memory.<module>`, drop `harborrag-memory` from your requirements, and run `pip uninstall harborrag-memory` before you install 2.0.0. [Removed symbols and replacements](docs/users/upgrading/2.0.0-reference.md#removed-symbols-and-their-replacements)
- **Breaking.** The unused long-term memory pipeline is removed: `HarborRAG().memory`, `MemoryManager`, rolling summaries, query rewriting, recall, entity anchoring and fact extraction, with every `HARBORRAG_MEMORY_*` setting and the `langchain` extra of `harborrag-adapters`. Chat already replayed only the last three exchanges, so answers do not change. `HARBORRAG_MEMORY_*` variables are ignored; delete `memory_*` keys from `runtime:` in `harborrag.yaml` or an SDK configuration file, which now refuse them. Erasing a user still removes the memories earlier releases stored in the control database; the vectors of memories that a 2.0.0a2 application extracted stay in Qdrant unless you remove them as described in [Erase a user's history](docs/users/chat/memory.md#erase-a-users-history). [Removed symbols and replacements](docs/users/upgrading/2.0.0-reference.md#removed-symbols-and-their-replacements)

#### harborrag-runtime

- **Breaking.** Legacy SDK knowledge methods, unused storage and parser aliases, and the unused memory extraction queue have been removed. [Removed symbols and replacements](docs/users/upgrading/2.0.0-reference.md#removed-symbols-and-their-replacements) · [#133](https://github.com/cbtw-apac/HarborRAG/pull/133) [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)

### Security

#### harborrag-adapters

- **Breaking.** Connectors constructed in Python require explicit credentials. GitHub and SharePoint enforce the configured source root, and outbound requests validate the destination before following redirects. [#117](https://github.com/cbtw-apac/HarborRAG/pull/117) [#120](https://github.com/cbtw-apac/HarborRAG/pull/120) [#124](https://github.com/cbtw-apac/HarborRAG/pull/124) [#139](https://github.com/cbtw-apac/HarborRAG/pull/139)
- **Breaking.** For model endpoints that require authentication, set an explicit API key on the deployment. A keyless configuration no longer forwards a provider key from the process environment. [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- SharePoint compares a URL entry in `allowed_sites` with the site URL Microsoft Graph reports, never the configured `site_url`. Before, a connection with a `site_id` and a `site_url` naming different sites could read the `site_id` site when only the `site_url` site was allowlisted. Such a connection now records the site as skipped with `NOT_IN_ALLOWLIST` and reads nothing. [#162](https://github.com/cbtw-apac/HarborRAG/pull/162) [#166](https://github.com/cbtw-apac/HarborRAG/pull/166)
- SharePoint sign-in errors redact client secrets and tenant details. Model validation, parser failures, and database diagnostics also omit sensitive inputs. [#123](https://github.com/cbtw-apac/HarborRAG/pull/123) [#143](https://github.com/cbtw-apac/HarborRAG/pull/143) [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- Jira role- or group-restricted comments are excluded from ingestion. Run each Jira connection once without a date filter to remove previously indexed restricted comments from active search. [Jira refresh instructions](docs/users/upgrading/2.0.0.md#run-each-jira-connection-once-in-full) · [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)

#### harborrag-app

- **Breaking.** HTTP API keys read with their owner’s permissions. Chat sessions and idempotent replays also use the owner identity. Under `source_acl`, connection listings and MCP source counts reflect the documents the reader can access. [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- Scraping the operations metrics endpoint requires a nonblank `HARBORRAG_METRICS_SCRAPE_TOKEN`. [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)

#### harborrag-runtime

- Erasing a user also erases their chat sessions, messages, session memories, and stored completion requests. [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)

#### Deployment

- **Breaking.** Migration `0049` clears legacy plaintext credentials and marks affected connections as errors. Re-enter the fields named in each connection’s status before running it. [Recovery steps](docs/users/upgrading/2.0.0.md#set-cleared-credentials-again) · [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- **Breaking.** MCP and Explorer use read-only PostgreSQL and MinIO accounts. On Compose, `scripts/deployment/dev.sh up` creates them; elsewhere, create them before starting MCP. [Account setup](docs/users/upgrading/2.0.0.md#upgrade-the-services-in-order) · MCP HTTP also limits requests per credential and checks the host and origin. [#137](https://github.com/cbtw-apac/HarborRAG/pull/137) [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)
- **Breaking.** Remote Qdrant, FalkorDB, and Temporal require TLS in staging and production. Insecure-remote overrides apply only in development. [#140](https://github.com/cbtw-apac/HarborRAG/pull/140)

### Known limitations

Graph and vector indexing still share a failure path. Permanently rejected documents may be fetched
again on the next run. Large graph searches, bulk retries, and replay of some closed alpha1
workflows also have restrictions. [Known limitations and affected operations](docs/users/upgrading/2.0.0-reference.md#known-limitations)

## [2.0.0a2] - 2026-10-26

Stored data is not migrated from 2.0.0a1: back up the control database and re-ingest every
source. Follow the [upgrade guide](docs/users/upgrading/README.md) before upgrading; entries marked
**Breaking** need action.

### Added

#### harborrag

- The `harborrag` CLI ships with every install; `harborrag[local]` adds the local-stack clients [#59](https://github.com/cbtw-apac/HarborRAG/pull/59)

#### harborrag-adapters

- Parsing for legacy Word `.doc` and PowerPoint `.ppt`/`.pps` files [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- SharePoint connector: crawl sites, libraries, folders or selected files, with allowlists and optional site pages [#90](https://github.com/cbtw-apac/HarborRAG/pull/90)
- SharePoint device-code sign-in, including for the Docker worker [#90](https://github.com/cbtw-apac/HarborRAG/pull/90) [#99](https://github.com/cbtw-apac/HarborRAG/pull/99)
- Jira custom fields are filterable on issues and their attachments [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)

#### harborrag-app

- `harborrag init` scaffolds a ready-to-run project with provider presets and data-source setup [#59](https://github.com/cbtw-apac/HarborRAG/pull/59)
- `harborrag ingest run` runs an ingestion in-process, without Temporal [#59](https://github.com/cbtw-apac/HarborRAG/pull/59)
- `harborrag doctor` checks the project, configuration and every backing store [#59](https://github.com/cbtw-apac/HarborRAG/pull/59) [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- `harborrag auth keys` issues, lists and revokes tenant-bound MCP reader keys [#85](https://github.com/cbtw-apac/HarborRAG/pull/85) [#89](https://github.com/cbtw-apac/HarborRAG/pull/89)
- `--timeout` option for `ingest watch`, `wait` and `start --wait` [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- `ingest start` takes the connector positionally, like `ingest run` [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- Pause, resume and cancel actions are recorded in the run's events [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)

#### harborrag-engine

- Placeholder graph nodes for links to sources not yet ingested, replaced once the target is published [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)

#### harborrag-mcp-server

- `find_entities` tool to search whole entities by facet [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)

#### harborrag-runtime

- Automatic purge of retired document versions after a configurable retention period [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- Searchable entity summaries that lead to their supporting evidence [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- Summary facets: filterable attributes copied from connector fields [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- Configurable entity summary length [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)

### Fixed

#### harborrag-adapters

- Corrupt or encrypted `.xls` files are reported as parser rejections [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- SharePoint handles deleted items and expired tokens without failing the run [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- Legacy secrets are migrated to the correct tenant [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

#### harborrag-app

- Interrupting or failing `ingest run` no longer leaves the run stuck [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- The API no longer submits the same run twice [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- `ingest pause`, `resume`, `cancel`, `status` and `watch` report correct results for finished and partial runs [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- Clearer error messages that never include credentials, and faster CLI startup [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)

#### harborrag-engine

- Retrieval works for users who can read more than 10,000 documents [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- Entity search honours all filters, and facet filters are case-insensitive [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- Graph reads and relation repair handle placeholder nodes and cross-scope links reliably [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

#### harborrag-mcp-server

- Tool output schemas are valid for MCP clients again [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- `find_entities` reports unknown facets instead of returning an empty result [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- A broken API key file denies access instead of revoking every key [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- Over-limit `mcp.yaml` values are lowered with a warning instead of stopping the server [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

#### harborrag-memory

- Memory retention settings are enforced [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- Memory recall works without an embedding model [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

#### harborrag-runtime

- Large sources no longer time out during discovery [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- Pausing and resuming an ingestion no longer fails the run or loses its progress [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- Re-ingesting content while its old version is being purged retries instead of failing [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- A retried chat request no longer interferes with a slow response still in progress [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- Summary and chat client failures no longer take down ingestion workers [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- A late cancellation can no longer overwrite a completed agent run [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- A warning is logged when a removed storage prefix setting is still set [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- One concise log line per failed document [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)

#### Deployment

- Removed unused variables from `env-example` [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

### Changed

#### harborrag-adapters

- **Breaking:** one storage namespace per tenant across Qdrant, FalkorDB and the object store; re-ingest after upgrading [#85](https://github.com/cbtw-apac/HarborRAG/pull/85) [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- LiteParse is the default parser, and the OCR server is now opt-in [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- `config/parsers.yaml` supports environment variables [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- **Breaking:** SharePoint requires the `Sites.Selected` permission and limits file types by default [#90](https://github.com/cbtw-apac/HarborRAG/pull/90)
- SharePoint shares one rate limit across workers, skips unreadable folders, and caps retries per file [#96](https://github.com/cbtw-apac/HarborRAG/pull/96) [#101](https://github.com/cbtw-apac/HarborRAG/pull/101)
- **Breaking:** Jira custom-field filter keys handle accented names; update saved filters and re-ingest [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- Local connectors reject unknown filters, and partial scans no longer retire documents [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)

#### harborrag-app

- **Breaking:** standardized CLI exit codes; failed or partial runs now exit 1 [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- In a repository checkout, ingestion uses the stack's PostgreSQL and object-store settings instead of a local SQLite database [#95](https://github.com/cbtw-apac/HarborRAG/pull/95) [#99](https://github.com/cbtw-apac/HarborRAG/pull/99)
- `auth keys` requires an up-to-date control database and reports clearer errors [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- Run ids cannot be reused [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- Clearer ingestion API responses when Temporal is unreachable or no longer knows a run [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- Inline progress display replaces the full-screen dashboard [#59](https://github.com/cbtw-apac/HarborRAG/pull/59)
- Local commands no longer require Temporal to be installed [#59](https://github.com/cbtw-apac/HarborRAG/pull/59)
- `harborrag init` keeps existing project files [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- CLI file paths resolve from the current directory [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

#### harborrag-engine

- Each source link is stored as a single graph edge, and duplicate attachment edges are removed [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- Duplicate search results are collapsed per source instead of across the whole corpus [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- Vector search results link directly to their graph nodes [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- More accurate unresolved-relation counts [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)

#### harborrag-mcp-server

- **Breaking:** graph chunk edges now point from structure to chunk, and graph traversal limits are lower [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- The MCP Explorer respects each tenant's limits [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

#### harborrag-memory

- Project-scope memories stay within the session unless enabled, and summary prompts are bounded [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

#### harborrag-runtime

- Summarization is off by default [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- Summaries indicate when some source documents are still missing [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- Summary reads no longer lock or write data [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- Faster summary updates and publication [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- Retired-version cleanup starts sooner and exposes metrics [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- Ingestion defaults tuned for smaller hosts [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- Faster ingestion workflows, with per-document cost independent of source size [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- The secrets encryption key is only required by processes that open secrets [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- Failed documents report a clear error code and stage, and parser rejections are not retried [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- Startup fails on mismatched embedding dimensions [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)

#### Deployment

- MinIO uses a new image that runs as a non-root user [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)

### Deprecated

#### harborrag-adapters

- The Confluence `max_child_pages` setting is ignored with a warning [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

### Removed

#### harborrag-app

- Textual ingestion dashboard [#59](https://github.com/cbtw-apac/HarborRAG/pull/59)

#### harborrag-mcp-server

- **Breaking:** `composed_evidence_search`, `verify_citations` and `get_document_metadata` tools; use `vector_search`, `fetch_evidence` and `get_document_context` instead [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)

#### harborrag-memory

- Unused `HARBORRAG_MEMORY_PII_REDACTION` setting [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

### Security

#### harborrag-adapters

- The `.ppt` parser is protected against crafted files that expand into huge output [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- SharePoint tokens are stored safely, and pre-authenticated download links are no longer kept [#96](https://github.com/cbtw-apac/HarborRAG/pull/96) [#98](https://github.com/cbtw-apac/HarborRAG/pull/98)
- Model configuration errors no longer print API keys [#98](https://github.com/cbtw-apac/HarborRAG/pull/98)

#### harborrag-app

- Project discovery only trusts directories owned by the current user [#59](https://github.com/cbtw-apac/HarborRAG/pull/59)
- Errors and logs no longer expose credentials [#95](https://github.com/cbtw-apac/HarborRAG/pull/95)
- Unauthenticated mode refuses non-local requests unless explicitly allowed [#98](https://github.com/cbtw-apac/HarborRAG/pull/98)

#### harborrag-core

- More credential field names are detected and redacted [#98](https://github.com/cbtw-apac/HarborRAG/pull/98)

#### harborrag-engine

- Retrieval diagnostics no longer reveal documents the caller cannot read [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

#### harborrag-mcp-server

- Reader keys cannot target all tenants [#85](https://github.com/cbtw-apac/HarborRAG/pull/85)
- In API key mode, the owner token is only accepted for single-tenant deployments [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)
- The MCP server no longer receives the secrets encryption key [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

#### harborrag-memory

- Shared memories can only be deleted or replaced by their author or a user with the required role [#96](https://github.com/cbtw-apac/HarborRAG/pull/96)

#### harborrag-runtime

- A tenant reindex no longer touches other tenants' cleanup jobs [#98](https://github.com/cbtw-apac/HarborRAG/pull/98)

## [2.0.0a1] - 2026-08-27

This is the first public HarborRAG 2.0 alpha release. Python package metadata,
distribution filenames, dependency pins, and release tags use the canonical
PEP 440 version `2.0.0a1`; release tooling also accepts `2.0.0-alpha` as an
operator-facing alias.

### Added

#### harborrag

- HarborRAG 2.0: a modular, provider-agnostic RAG framework built from eight independently testable packages [#1](https://github.com/cbtw-apac/HarborRAG/pull/1) [#6](https://github.com/cbtw-apac/HarborRAG/pull/6)
- One `harborrag` install, with extras for the CLI, HTTP API, MCP server, chat, Temporal and each storage provider [#31](https://github.com/cbtw-apac/HarborRAG/pull/31)
- Python SDK with ingestion, retrieval, graph and chat services behind one async client [#32](https://github.com/cbtw-apac/HarborRAG/pull/32)

#### harborrag-adapters

- Connectors for local files, GitHub, Confluence, Jira and SharePoint, including comments and attachments [#2](https://github.com/cbtw-apac/HarborRAG/pull/2) [#6](https://github.com/cbtw-apac/HarborRAG/pull/6)
- Parsers for text, Markdown, HTML, JSON, CSV/Excel, Word, ODT, EPUB, PowerPoint, images and PDF [#2](https://github.com/cbtw-apac/HarborRAG/pull/2) [#9](https://github.com/cbtw-apac/HarborRAG/pull/9)
- Choice of PDF engines: PyMuPDF, Docling, LiteParse, MinerU or PaddleOCR [#2](https://github.com/cbtw-apac/HarborRAG/pull/2) [#9](https://github.com/cbtw-apac/HarborRAG/pull/9)
- Chat, embedding and reranking clients with configurable providers [#4](https://github.com/cbtw-apac/HarborRAG/pull/4)
- Storage on PostgreSQL, S3-compatible object storage, Qdrant, FalkorDB and Redis [#5](https://github.com/cbtw-apac/HarborRAG/pull/5) [#7](https://github.com/cbtw-apac/HarborRAG/pull/7)
- Confluence pages are converted into structured text and tables [#16](https://github.com/cbtw-apac/HarborRAG/pull/16)
- Optional attachment ingestion for Confluence and Jira [#19](https://github.com/cbtw-apac/HarborRAG/pull/19)
- Local file discovery reports skipped files with a reason [#14](https://github.com/cbtw-apac/HarborRAG/pull/14)

#### harborrag-app

- `harborrag` operator CLI [#1](https://github.com/cbtw-apac/HarborRAG/pull/1)
- HTTP control-plane API with authentication, role-based access, health checks and a standard error format [#7](https://github.com/cbtw-apac/HarborRAG/pull/7)
- Read APIs for projects, sources, activity, settings and metrics [#11](https://github.com/cbtw-apac/HarborRAG/pull/11)
- Ingestion and connection APIs with live progress streaming [#25](https://github.com/cbtw-apac/HarborRAG/pull/25) [#34](https://github.com/cbtw-apac/HarborRAG/pull/34)

#### harborrag-engine

- Ingestion pipeline that skips unchanged documents instead of re-parsing and re-embedding them [#12](https://github.com/cbtw-apac/HarborRAG/pull/12) [#22](https://github.com/cbtw-apac/HarborRAG/pull/22)
- Table-aware chunking [#15](https://github.com/cbtw-apac/HarborRAG/pull/15) [#16](https://github.com/cbtw-apac/HarborRAG/pull/16)
- Dense, sparse and hybrid retrieval that only cites the current version of a document [#12](https://github.com/cbtw-apac/HarborRAG/pull/12) [#27](https://github.com/cbtw-apac/HarborRAG/pull/27)
- Knowledge graph of document structure and source relationships [#12](https://github.com/cbtw-apac/HarborRAG/pull/12) [#38](https://github.com/cbtw-apac/HarborRAG/pull/38)
- Retrieval-grounded chat with streaming, and a bounded multi-turn agent [#22](https://github.com/cbtw-apac/HarborRAG/pull/22)

#### harborrag-mcp-server

- MCP server with `vector_search` and graph tools for triplets, paths and subgraphs [#10](https://github.com/cbtw-apac/HarborRAG/pull/10) [#22](https://github.com/cbtw-apac/HarborRAG/pull/22) [#27](https://github.com/cbtw-apac/HarborRAG/pull/27)

#### harborrag-memory

- Short-term and working memory for chat sessions [#22](https://github.com/cbtw-apac/HarborRAG/pull/22)

#### harborrag-runtime

- Durable ingestion on Temporal: survives worker restarts, retries single documents, and supports pause, resume and cancel [#12](https://github.com/cbtw-apac/HarborRAG/pull/12) [#24](https://github.com/cbtw-apac/HarborRAG/pull/24)
- Rebuild vector and graph indexes from stored content without re-crawling sources [#12](https://github.com/cbtw-apac/HarborRAG/pull/12)
- Temporal settings in YAML configuration [#32](https://github.com/cbtw-apac/HarborRAG/pull/32)

#### Deployment

- Docker Compose stack and `dev.sh` scripts to run the full stack locally [#22](https://github.com/cbtw-apac/HarborRAG/pull/22) [#32](https://github.com/cbtw-apac/HarborRAG/pull/32)

#### Documentation

- Public documentation website with interactive architecture and feature sections [#31](https://github.com/cbtw-apac/HarborRAG/pull/31) [#40](https://github.com/cbtw-apac/HarborRAG/pull/40)
- Data-lifecycle, runtime-reliability, publication and security guides [#31](https://github.com/cbtw-apac/HarborRAG/pull/31)

#### Development

- Pre-commit and pre-push hooks running the same quality gates as CI [#28](https://github.com/cbtw-apac/HarborRAG/pull/28)

### Fixed

#### harborrag-adapters

- CMYK images are converted before OCR [#37](https://github.com/cbtw-apac/HarborRAG/pull/37)
- Clearer errors for undecodable text files and password-protected presentations [#18](https://github.com/cbtw-apac/HarborRAG/pull/18) [#22](https://github.com/cbtw-apac/HarborRAG/pull/22)

#### harborrag-engine

- Retrieval never returns a superseded document version during a concurrent publish [#31](https://github.com/cbtw-apac/HarborRAG/pull/31)
- Graph subgraph search returns complete results and no longer times out on large graphs [#35](https://github.com/cbtw-apac/HarborRAG/pull/35)
- Jira subtasks no longer appear as a separate node from their parent issue [#33](https://github.com/cbtw-apac/HarborRAG/pull/33)
- The graph keeps page and issue membership separate from document structure across all connectors [#38](https://github.com/cbtw-apac/HarborRAG/pull/38)
- Relation filters only accept relation types the graph actually stores [#36](https://github.com/cbtw-apac/HarborRAG/pull/36)

#### harborrag-mcp-server

- The local MCP HTTP server works on Windows [#26](https://github.com/cbtw-apac/HarborRAG/pull/26)

#### harborrag-runtime

- Parsing falls back to in-process when a subprocess cannot start, instead of failing the document [#30](https://github.com/cbtw-apac/HarborRAG/pull/30)

#### Documentation

- Website build fixes for link checking, coverage pages, UTF-8 output and asset paths [#43](https://github.com/cbtw-apac/HarborRAG/pull/43) [#44](https://github.com/cbtw-apac/HarborRAG/pull/44) [#45](https://github.com/cbtw-apac/HarborRAG/pull/45) [#48](https://github.com/cbtw-apac/HarborRAG/pull/48)

### Changed

#### harborrag

- License changed to Apache 2.0 [#3](https://github.com/cbtw-apac/HarborRAG/pull/3)

### Security

#### harborrag-adapters

- Connector credentials are encrypted at rest [#25](https://github.com/cbtw-apac/HarborRAG/pull/25)
- Outbound requests to private or disallowed addresses are blocked [#8](https://github.com/cbtw-apac/HarborRAG/pull/8)

#### harborrag-app

- Every control-plane API call is limited to the caller's tenant [#23](https://github.com/cbtw-apac/HarborRAG/pull/23)
- Secrets are redacted from API responses and diagnostics [#8](https://github.com/cbtw-apac/HarborRAG/pull/8) [#11](https://github.com/cbtw-apac/HarborRAG/pull/11)
- Production refuses to run on the default SQLite database [#8](https://github.com/cbtw-apac/HarborRAG/pull/8)

#### harborrag-mcp-server

- The audit log refuses symlinks and other unsafe files [#26](https://github.com/cbtw-apac/HarborRAG/pull/26) [#27](https://github.com/cbtw-apac/HarborRAG/pull/27)

#### Deployment

- Database, MinIO and Grafana passwords must be supplied by the operator [#31](https://github.com/cbtw-apac/HarborRAG/pull/31)

[Unreleased]: https://github.com/cbtw-apac/HarborRAG/compare/harborrag-v2.0.1...HEAD
[2.0.1]: https://github.com/cbtw-apac/HarborRAG/compare/harborrag-v2.0.0...harborrag-v2.0.1
[2.0.0]: https://github.com/cbtw-apac/HarborRAG/compare/harborrag-v2.0.0a2...harborrag-v2.0.0
[2.0.0a2]: https://github.com/cbtw-apac/HarborRAG/compare/harborrag-v2.0.0a1...harborrag-v2.0.0a2
[2.0.0a1]: https://github.com/cbtw-apac/HarborRAG/releases/tag/harborrag-v2.0.0a1
