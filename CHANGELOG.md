# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

Upgrade to 2.1.0 first, then follow the [upgrade guide](docs/users/upgrading/2.2.0.md).

### Added

#### harborrag-adapters

- RTF, OpenDocument spreadsheets and presentations, `.docm`, `.xlsb`, `.ppsx` and `.ppsm` files can be read, also as attachments. List them in a connection's `allowed_extensions`.

### Changed

#### harborrag-adapters

- Each adapter family package now exports every name HarborRAG's own services use, so import from `harborrag_adapters.repositories` and its siblings. The text, file and lifecycle helpers became private; the upgrade guide lists the moved names.
- Startup warns that model budget windows are counted per process when budgets run beside Redis-backed services.
- Markdown files keep numbered lists, quoted notes, footnotes and one-column tables, and names such as `__init__` are no longer read as bold text.
- **Breaking.** PDFs and images are read by a page reader, a web service that must run beside the ingestion workers. Headings, lists and tables reach search, from scanned pages too. `dev.sh` starts one built on Myna-OCR; while it is down, documents wait and are tried again. The next sync of every connection reads all of its documents again. [Run a page reader](docs/users/upgrading/2.2.0.md#run-a-page-reader)
- Word, Excel, PowerPoint and OpenDocument files keep their headings, lists, footnotes and speaker notes apart, so search names the right section. AnyDoc reads all of them. The page headers and footers, comments and text boxes of a `.doc` file are no longer read.

### Removed

#### harborrag-adapters

- **Breaking.** `python -m harborrag_adapters.models` is gone; check a model catalog with `harborrag doctor`.
- **Breaking.** The `chunking-tokens` extra is gone, with the Markdown chunker and the token counter it served.
- **Breaking.** Adapter code that no HarborRAG service used is gone: the generic graph and object-store clients, the cloud secret resolvers and the old parser aliases. The upgrade guide lists what replaces each name.
- **Breaking.** LiteParse, Docling, MinerU, PaddleOCR, PyMuPDF, RapidOCR and pytesseract are gone, with the PDF profiles, the engine lists and `HARBORRAG_OCR_SERVER_URL`. Installing the parsers no longer downloads PyTorch.
- **Breaking.** The engines built on openpyxl, xlrd, python-pptx, odfpy and olefile are gone, with their classes; the `parsers` extra installs `firecrawl-anydoc` instead.
- **Breaking.** The parser packages below `harborrag_adapters.parsers` are gone; import parsers, engines and their settings from `harborrag_adapters.parsers` itself.

#### harborrag-runtime

- **Breaking.** The helpers that stored a question and its answer in separate writes are gone; nothing called them.

#### harborrag-core

- **Breaking.** The graph port no longer has the three methods that removed graph records left by earlier releases; nothing called them.
- **Breaking.** Schemas, ID types and errors that no HarborRAG code used are gone, among them the generic graph node and edge models. The upgrade guide lists them.

#### Deployment

- **Breaking.** The GPU worker image is gone, with its Compose file and the `--device` option of `dev.sh`. No parser runs a model inside the worker any more.

### Fixed

#### harborrag-adapters

- A per-request cost limit that cannot be enforced stops the model client at startup instead of rejecting every request.
- A vector search with a score threshold stops at the first result below it instead of reading the rest of the collection.
- GitHub discovery walks the repository once instead of again for every page.
- A Jira issue keeps the names of its attachments. An ingestion stored an empty list instead. An issue already indexed gains the names the next time it changes in Jira or you reprocess it.

#### harborrag-runtime

- In development, ingestion migrates the control database instead of creating tables later upgrades cannot migrate.

## [2.1.0] - Not released yet

Upgrade to 2.0.1 first, then follow the [upgrade guide](docs/users/upgrading/2.1.0.md). Stop every
process of the old release, and start the API before the MCP server.

### Added

#### harborrag

- `AccessScope` can be imported from `harborrag`, and the SDK examples pass the scope a search needs. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- A check maps every known way around access control to the tests that prove it closed, and fails when a mapped test is missing or leaves the access-control test group. [#223](https://github.com/cbtw-apac/HarborRAG/pull/223)
- Strict access-control test runs fail when a test layer is missing, when they run in parallel or when an access test skips itself, and `make acl-e2e-stack` checks a development stack and resets its test tenants before it runs the end-to-end suites against it. [#223](https://github.com/cbtw-apac/HarborRAG/pull/223)

#### harborrag-app

- `harborrag auth bootstrap-admin` creates a tenant's first admin user, an admin group with an admin grant on the whole tenant, and a personal key written to a private file. With `--reissue` it gives an existing tenant admin a new key when the old one expired, was revoked or was lost. [#181](https://github.com/cbtw-apac/HarborRAG/pull/181)
- Manage users, groups, grants and API keys over HTTP, and check whether a person can see a document. [#187](https://github.com/cbtw-apac/HarborRAG/pull/187)
- Label the data an earlier release indexed with its tenant, project and source, without re-embedding, and check that every stored point and graph record carries them. [#188](https://github.com/cbtw-apac/HarborRAG/pull/188)
- Search over HTTP for the passages your key may read, optionally limited to projects or sources you name. [#192](https://github.com/cbtw-apac/HarborRAG/pull/192)
- An open chat or ingestion event stream checks its key again while it runs, and ends with an error event once the key no longer passes. [#192](https://github.com/cbtw-apac/HarborRAG/pull/192)
- Read one passage over HTTP by the ID a search returned; a passage your key may not read answers not found, like an unknown ID. [#194](https://github.com/cbtw-apac/HarborRAG/pull/194)
- `harborrag acl canary-reset` checks that the management DSN and stack URLs name the same database, verifies project and source ownership, and resets the development stack’s test tenants to the canary corpus. It writes the new keys to a private file. [#209](https://github.com/cbtw-apac/HarborRAG/pull/209)
- Connection reads, saves and lists show `source_id`, the ID a grant on one source names. [#209](https://github.com/cbtw-apac/HarborRAG/pull/209)
- Every HTTP route is now checked with every test key for the status it answers, the sources its results come from and the document text the key must not see. [#212](https://github.com/cbtw-apac/HarborRAG/pull/212)
- `make acl-e2e` runs the access-control demo and HTTP checks on disposable services or a development stack. PostgreSQL outages require explicit opt-in on a stack. Qdrant outages and log and trace checks run in process. [#212](https://github.com/cbtw-apac/HarborRAG/pull/212)
- Search hits show the headings above each passage. [#226](https://github.com/cbtw-apac/HarborRAG/pull/226)
- An ingestion shows which version of its connection it used. [#226](https://github.com/cbtw-apac/HarborRAG/pull/226)
- `harborrag doctor` warns when the stack's env files still set a setting that 2.1.0 removed, and when rows are stored in the wildcard tenant `*`. [#240](https://github.com/cbtw-apac/HarborRAG/pull/240)
- `harborrag doctor` says in which tables the wildcard rows are, and warns about projects and connections that no listing can show. [#243](https://github.com/cbtw-apac/HarborRAG/pull/243)

#### harborrag-adapters

- Migration `0057` adds two nullable columns to `schedules`: which slot waits for the connection, and which runs were already counted. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- The control database stores users, groups, memberships, grants, API keys and an audit log, and rejects a grant or membership that crosses tenants or names a source outside its project. Two read-only database roles serve permission lookups. Migration `0053` revokes `TEMPORARY` on the control database from `PUBLIC`, and stops when `PUBLIC` holds a privilege on an access table. [#175](https://github.com/cbtw-apac/HarborRAG/pull/175)
- Permission lookups read users, groups, grants and keys from the control database through a read-only login. They fail closed when the database is slow or down, and refuse a login that could change the access tables or shadow them, a SQLite database outside `dev`, and a malformed URL. Nothing calls them yet. [#178](https://github.com/cbtw-apac/HarborRAG/pull/178)
- The upgrade labels each existing document with the project and source of its connection, in small committed batches, without re-ingesting anything. A run that stops part way resumes where it stopped. Documents whose source no longer exists stay unlabelled and are counted in the upgrade log. Every document then names both its project and its source, or neither, and its labels must name a source of its own tenant. [#179](https://github.com/cbtw-apac/HarborRAG/pull/179)
- Chat model telemetry records the ID of the HarborRAG key behind each call. [#202](https://github.com/cbtw-apac/HarborRAG/pull/202)

#### harborrag-runtime

- New settings for the read-only database login that permission lookups use, their timeout and how long a resolved key is reused. Outside `dev` the login is required once a later release starts reading permissions. [#178](https://github.com/cbtw-apac/HarborRAG/pull/178)
- Set how long one FalkorDB command may run, so label checks on a large tenant can finish. [#188](https://github.com/cbtw-apac/HarborRAG/pull/188)
- Set how many extra hits a search reads, so hits the access check removes rarely leave a page of results short. [#191](https://github.com/cbtw-apac/HarborRAG/pull/191)
- Every protected HTTP request and MCP tool call leaves one access decision record and metrics, with IDs and counts only. [#202](https://github.com/cbtw-apac/HarborRAG/pull/202)

#### harborrag-core

- The core package holds the access rules: what a caller's grants let it read or do, and which projects and sources they reach. [#177](https://github.com/cbtw-apac/HarborRAG/pull/177)

#### harborrag-engine

- The engine turns an API key into the caller's access, checks each request against it, and re-checks search results before they are returned. [#177](https://github.com/cbtw-apac/HarborRAG/pull/177)
- The engine can add users and groups, change memberships, grant and revoke access, issue, rotate and revoke keys, and explain why a person or a key can or cannot read a document. Each change is checked against the caller's key and admin grants, again at the moment it is saved, and recorded in the audit log. [#181](https://github.com/cbtw-apac/HarborRAG/pull/181)

#### harborrag-mcp-server

- Ask the `whoami` tool which key, groups and grants your MCP calls run with. [#196](https://github.com/cbtw-apac/HarborRAG/pull/196)
- Narrow `vector_search` to the projects or sources you name. [#201](https://github.com/cbtw-apac/HarborRAG/pull/201)

#### Deployment

- Alerts for access drift and other final-check drops, with runbooks, and an Access row on the Online overview and MCP and retrieval dashboards. [#202](https://github.com/cbtw-apac/HarborRAG/pull/202)
- Troubleshooting explains how to find a connection or project removal that waits on a failing cleanup, and how to release it without leaving the removed content in Qdrant. [#209](https://github.com/cbtw-apac/HarborRAG/pull/209)

### Changed

#### Continuous integration

- Draft pull requests check affected packages without starting database services. A new commit cancels older checks on the same pull request or development branch.
- Full validation runs access-control tests once across three isolated jobs. Branches with a required merge queue can defer full validation to the queued commit.
- Publication verifies the tagged commit and both distribution archives before the PyPI upload.
- Access-control test runs no longer drop each other's template database, and runs against a development stack no longer need the API's cache time. [#247](https://github.com/cbtw-apac/HarborRAG/pull/247)

#### harborrag-app

- **Breaking.** `harborrag auth keys` and `harborrag auth bootstrap-admin` read the control database DSN from the file `HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE` names, which must be a regular file readable only by its owner, and refuse to start without it. `HARBORRAG_CONTROL_DB_URL` and `env/.env.database` no longer pick the database for these commands. [#174](https://github.com/cbtw-apac/HarborRAG/pull/174)
- **Breaking.** A HarborRAG key is the only credential the API accepts, so sign-in tokens and the open development mode are gone and the API will not start while their settings are present. A client that managed connections or ingestions with an `editor` token needs a key with an `ingestor` or `admin` grant on the whole tenant. [#183](https://github.com/cbtw-apac/HarborRAG/pull/183)
- **Breaking.** The call that says who you are now describes the key that made the request, with its groups and grants. [#183](https://github.com/cbtw-apac/HarborRAG/pull/183)
- **Breaking.** A tenant outside the key's grants now answers not found instead of forbidden. [#183](https://github.com/cbtw-apac/HarborRAG/pull/183)
- **Breaking.** Outside development, the API will not start without the read-only database login for permission lookups, or with a login that can change the access tables. [#183](https://github.com/cbtw-apac/HarborRAG/pull/183)
- A revoked key can keep working over HTTP and MCP for up to `HARBORRAG_ACCESS_CACHE_TTL_SECONDS`, 60 seconds by default, because neither server looks a key up on every call any more. [#183](https://github.com/cbtw-apac/HarborRAG/pull/183)
- A flood of invented API keys can no longer keep recently used keys from being checked. While one lasts, a key not used in the last hour may get `503 dependency_unavailable`. [#183](https://github.com/cbtw-apac/HarborRAG/pull/183)
- The API's published schema names each operation's access class, action and lowest key role. [#183](https://github.com/cbtw-apac/HarborRAG/pull/183)
- Runs started over HTTP record the API key as their trigger for every key, a personal one included, for now. [#183](https://github.com/cbtw-apac/HarborRAG/pull/183)
- A change that would leave a tenant without an admin is refused. [#187](https://github.com/cbtw-apac/HarborRAG/pull/187)
- Validation errors no longer repeat a submitted value or the name of an unknown field. [#187](https://github.com/cbtw-apac/HarborRAG/pull/187)
- **Breaking.** Chat answers only from what your key may read: a project or connection outside its grants answers not found, and chat no longer reads the knowledge graph. [#192](https://github.com/cbtw-apac/HarborRAG/pull/192)
- **Breaking.** Chat from the command line reads the whole tenant it acts in, and outside development it needs the read-only access database login. [#192](https://github.com/cbtw-apac/HarborRAG/pull/192)
- Runs started with a personal key record its user; with a service key they record the key's group. [#192](https://github.com/cbtw-apac/HarborRAG/pull/192)
- **Breaking.** A session's history leaves out the text and citations of any answer given before your key's access changed, and of every answer stored before this release, and later turns no longer send those answers to the model. [#194](https://github.com/cbtw-apac/HarborRAG/pull/194)
- **Breaking.** A stored chat answer is no longer shown, sent to the model or returned to a retry once a document it cites was removed or left your key's access. [#268](https://github.com/cbtw-apac/HarborRAG/pull/268)
- **Breaking.** The connection picker lists only the connections your key may read, and a project outside its grants answers not found. [#194](https://github.com/cbtw-apac/HarborRAG/pull/194)
- Search hits say where each passage sits in its document, such as its page or line range. [#195](https://github.com/cbtw-apac/HarborRAG/pull/195)
- Reading a passage by its ID returns the same fields as a search hit. [#226](https://github.com/cbtw-apac/HarborRAG/pull/226)
- **Breaking.** A tenant ID with whitespace or an invisible or control character is refused as invalid over HTTP instead of answering not found, and the command line refuses the wildcard tenant, and any other tenant ID a tenant record would refuse, before the command runs. [#224](https://github.com/cbtw-apac/HarborRAG/pull/224)
- **Breaking.** An ID that is empty, too long or holds a control character is refused as invalid, and so is a name with a NUL character. Some of these ended in a server error. [#265](https://github.com/cbtw-apac/HarborRAG/pull/265)

#### harborrag-core

- **Breaking.** In `ScheduleRepositoryPort`, `record_run_outcome` takes `run`, an `EndedRun` or `None`, and `claim_queue` and `release_queue` take `due_at`. Custom implementations must accept them. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- **Breaking.** Every `ApiKeyManager` method takes a `StorageOperationContext`: platform-scoped for `get_by_key_id` and `revoke`, scoped to the key's tenant for the rest. `ApiKeyManager` gains `get_by_key_id` and loses `create`, because the access admin service issues keys, and the new `harborrag_core.ports.known_tenants.KnownTenants` port reports whether a tenant is known. `AccessContext` gains a `boundary` whose `platform` value goes with the reserved tenant `PLATFORM_TENANT_ID`. Custom implementations must accept and check the context. [#174](https://github.com/cbtw-apac/HarborRAG/pull/174) [#177](https://github.com/cbtw-apac/HarborRAG/pull/177) [#181](https://github.com/cbtw-apac/HarborRAG/pull/181)
- **Breaking.** Graph storage plug-ins must now accept source labels on every write. [#185](https://github.com/cbtw-apac/HarborRAG/pull/185)
- **Breaking.** Vector store plug-ins must take the caller's access on every search and refuse a call without it. [#190](https://github.com/cbtw-apac/HarborRAG/pull/190)
- **Breaking.** Graph store plug-ins must refuse a traversal that carries no access scope. [#193](https://github.com/cbtw-apac/HarborRAG/pull/193)
- **Breaking.** The access-control test corpus uses generic names: tenant `CANARY-TENANT-A`, project "Project A", and sources `employees` and `recruiting`. Import `TENANT_A` and `STALE_EMPLOYEES_TOKEN` from `harborrag_core.security.canary_corpus`. Project IDs are unique across tenants, so before you reset a development stack's test tenants with `harborrag acl canary-reset`, delete the earlier test tenant's projects or start from a fresh control database. [#212](https://github.com/cbtw-apac/HarborRAG/pull/212)
- **Breaking.** `ConnectionRevisionRepositoryPort` gains `delete_for_source`. Custom implementations must add it. [#227](https://github.com/cbtw-apac/HarborRAG/pull/227)
- **Breaking.** `IngestionReliabilityPort` gains `renew_cleanup` and loses `start_cleanup`, and a cleanup is ended with the job its claim returned. Custom implementations must follow. [#227](https://github.com/cbtw-apac/HarborRAG/pull/227)
- **Breaking.** `ProjectRepositoryPort` gains `has_any`, which tells whether any project is stored. Custom implementations must add it. [#224](https://github.com/cbtw-apac/HarborRAG/pull/224)
- **Breaking.** Project and job stores must refuse a write that comes too late, such as an update of a deleted project. Custom implementations must follow. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)
- **Breaking.** `PendingEffectRepositoryPort.list_pending` takes an `after` cursor. Custom implementations must add it. [#230](https://github.com/cbtw-apac/HarborRAG/pull/230)
- **Breaking.** `ConversationTurn` carries the citations of its answer. Custom conversation stores must return them. [#268](https://github.com/cbtw-apac/HarborRAG/pull/268)
- **Breaking.** The Python SDK's access context and scope refuse a tenant ID that a tenant record would refuse, such as the wildcard or one with whitespace. [#224](https://github.com/cbtw-apac/HarborRAG/pull/224)

#### harborrag-engine

- **Breaking.** `ApiKeyManagementService` no longer issues keys; `AccessAdminService` does. Its `list_keys` takes the `operator`, and `revoke_key` raises `KeyNotFound` for an unknown key ID. Keys issued in `staging` may live up to 90 days instead of 30. [#174](https://github.com/cbtw-apac/HarborRAG/pull/174) [#181](https://github.com/cbtw-apac/HarborRAG/pull/181)

#### harborrag-adapters

- The upgrade moves every MCP key stored in the control database into the new access tables. Each key keeps its secret, its state and its old owner, and gets read access to its tenant. Keys in `config/mcp/keys.yaml` and the owner token do not move. The old key table then refuses every change, so a 2.0.1 `auth keys` command fails instead of reporting a revocation that has no effect. [#181](https://github.com/cbtw-apac/HarborRAG/pull/181)
- **Breaking.** The MCP server refuses to start when its database login can write to any table, or create objects in the database, temporary tables included, or in a schema. Before, it checked reads only. [#181](https://github.com/cbtw-apac/HarborRAG/pull/181)
- The upgrade stops and says what to run when the read-only access role can log in, because only the search login may. [#229](https://github.com/cbtw-apac/HarborRAG/pull/229)

#### harborrag-runtime

- **Breaking.** Deleting a project, or purging a connection, is refused while an access grant still names it or one of its sources; revoke those grants first. A delete without purge still works. [#182](https://github.com/cbtw-apac/HarborRAG/pull/182)
- Ingestion stamps the tenant, project and source on every document, chunk and graph record, and refuses an invalid source mapping. [#185](https://github.com/cbtw-apac/HarborRAG/pull/185)
- **Breaking.** An ingestion run started before the upgrade fails instead of indexing without labels. [#185](https://github.com/cbtw-apac/HarborRAG/pull/185)
- A new document version is published only when its document and every chunk carry the run's source labels. [#186](https://github.com/cbtw-apac/HarborRAG/pull/186)
- The final-check drop counter replaces the old stale-candidate rejection counter, and the API serves it on `/metrics`, so its alerts need no OpenTelemetry export. [#202](https://github.com/cbtw-apac/HarborRAG/pull/202)
- **Breaking.** Rows that an older command line stored in the wildcard tenant belong to no tenant any more: listings skip them with a warning, and the upgrade guide shows how to remove them. [#224](https://github.com/cbtw-apac/HarborRAG/pull/224)
- Background summaries need only their own approval, which covers every source with published documents in the worker's tenant, so a worker that set it without the old corpus setting now starts and summarizes. [#224](https://github.com/cbtw-apac/HarborRAG/pull/224)
- An ingestion from before its connection was deleted may not be retried. Start a new ingestion of the connection instead. [#227](https://github.com/cbtw-apac/HarborRAG/pull/227)
- **Breaking.** An application service of your own must extend `BaseAppService`. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)

#### harborrag-engine

- Every search reads only the projects and sources the caller may read, inside Qdrant's dense, sparse and fused queries, and leaves out a hit whose document is stale or outside the caller's access before anything uses it. [#190](https://github.com/cbtw-apac/HarborRAG/pull/190)
- **Breaking.** A search with no access scope returns nothing, where it used to read the whole tenant. [#190](https://github.com/cbtw-apac/HarborRAG/pull/190)
- **Breaking.** Search no longer checks a document's own permission snapshot, in `source_acl` mode either. What the caller's grants cover decides, so do not grant a whole source to someone who may read only some of its documents. [#190](https://github.com/cbtw-apac/HarborRAG/pull/190)
- The new metric `harborrag_access_final_check_dropped_total` counts the search candidates the final access check drops, by reason. A drop for a label that disagrees with PostgreSQL also logs a warning. [#190](https://github.com/cbtw-apac/HarborRAG/pull/190)
- **Breaking.** Knowledge graph searches and the document and source listings refuse every call, from the MCP tools and the Python SDK alike, and so does a search that asks for the graph. [#193](https://github.com/cbtw-apac/HarborRAG/pull/193)
- Reading a passage, a document's context or its metadata by ID checks the caller's access at read time, and an item outside it answers exactly like one that does not exist. [#193](https://github.com/cbtw-apac/HarborRAG/pull/193)

#### Deployment

- The development setup now gives the local MCP server a read-only database login for permission checks. [#190](https://github.com/cbtw-apac/HarborRAG/pull/190)
- The Compose worker now receives the summary processing revision, so changing it takes effect. [#224](https://github.com/cbtw-apac/HarborRAG/pull/224)
- **Breaking.** The Docker Compose stack now stores files in RustFS, which starts empty, so an existing stack has to start again as a new installation. [How to upgrade](docs/users/upgrading/2.1.0.md#start-the-docker-compose-stack-again) · [#284](https://github.com/cbtw-apac/HarborRAG/pull/284)

#### harborrag-mcp-server

- **Breaking.** Every MCP tool call runs for a HarborRAG key and reads only what its grants cover: stdio needs a key, the owner token reads nothing, the key file is gone, and refusals read as one short outcome. [#196](https://github.com/cbtw-apac/HarborRAG/pull/196)
- A stdio MCP server refuses to start with a key issued for another environment, instead of failing every call. [#196](https://github.com/cbtw-apac/HarborRAG/pull/196)
- **Breaking.** The MCP server serves five tools; the graph, entity and document-listing tools are hidden until they can respect a key's grants, and a call to one answers as an unknown tool. [#201](https://github.com/cbtw-apac/HarborRAG/pull/201)
- **Breaking.** `vector_search` searches passages only: its graph mode and graph observation option are gone. [#201](https://github.com/cbtw-apac/HarborRAG/pull/201)
- **Breaking.** The source list over MCP shows only the sources your key may read that have labelled documents, and gives the project and source IDs a search can narrow to. [#201](https://github.com/cbtw-apac/HarborRAG/pull/201)
- **Breaking.** The Explorer offers evidence search, reading and the source list only. [#201](https://github.com/cbtw-apac/HarborRAG/pull/201)
- Outside development, the MCP server refuses to start on any database login that can do more than it needs. Before, it checked only the `harborrag_mcp` login. [#228](https://github.com/cbtw-apac/HarborRAG/pull/228)
- **Breaking.** A tenant ID with whitespace or an invisible or control character is refused as invalid instead of trimmed or looked up, as the HTTP API refuses it. [#224](https://github.com/cbtw-apac/HarborRAG/pull/224)

### Removed

#### harborrag-app

- **Breaking.** `harborrag auth keys create` is removed; a tenant's first key comes from `harborrag auth bootstrap-admin`, and keys from earlier releases keep working as their old owner. [#181](https://github.com/cbtw-apac/HarborRAG/pull/181)
- The doctor no longer reports a corpus mode, and the command line no longer reads the removed settings from the API env file. [#224](https://github.com/cbtw-apac/HarborRAG/pull/224)
- `harborrag doctor` no longer takes `--tenant`, which it ignored. [#240](https://github.com/cbtw-apac/HarborRAG/pull/240)

#### harborrag-runtime

- **Breaking.** The shared-tenant corpus settings are gone: every service refuses to start while one is still set, and a group that should read a whole tenant needs a tenant-wide reader grant. [#224](https://github.com/cbtw-apac/HarborRAG/pull/224)

#### harborrag-core

- **Breaking.** The Python SDK's access context no longer takes a corpus mode, and the shared-tenant helpers are gone; give each request a scope instead. [#224](https://github.com/cbtw-apac/HarborRAG/pull/224)

#### harborrag-engine

- **Breaking.** The old API key verifier is gone; keys are checked only through the access service. [#224](https://github.com/cbtw-apac/HarborRAG/pull/224)

### Fixed

#### harborrag-app

- The project list no longer fails when an imported project has an ID that a new project may not use. [#267](https://github.com/cbtw-apac/HarborRAG/pull/267)
- `harborrag_ingestion_source_last_run_status` and `harborrag_ingestion_source_last_success_timestamp_seconds` report each connection once. A failed backfill no longer keeps the *Source run failed* alert firing after later runs succeed, and neither does a deleted connection. [#182](https://github.com/cbtw-apac/HarborRAG/pull/182)
- An open chat or ingestion event stream ends within `HARBORRAG_ACCESS_CACHE_TTL_SECONDS` of its key being revoked. It could stay open for up to twice as long. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- The API description of an ingestion's settings revision no longer says that it identifies the connection. [#226](https://github.com/cbtw-apac/HarborRAG/pull/226)
- When Qdrant, FalkorDB or PostgreSQL refuses HarborRAG's own credentials, the API answers that the dependency is unavailable instead of an internal error. [#230](https://github.com/cbtw-apac/HarborRAG/pull/230)
- A FalkorDB outage is reported as `graph`, not as `redis`. [#230](https://github.com/cbtw-apac/HarborRAG/pull/230)
- The API answers `503` instead of `500` when a store refuses more requests or Qdrant fails over gRPC. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- Search and chat answer `503` instead of `500` while a model they need is down, without the provider's error text. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- A database that never answers is reported as unavailable, no longer as a request that took too long. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- A key whose tenant ID only an older release accepted answers `503` instead of `500`. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- An ingestion event stream whose source fails ends with an `error` event instead of breaking off. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- An event stream that reconnects with an impossible last event ID starts from the beginning instead of failing. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- `/readyz` and `harborrag doctor` check an access database on another server separately, and accept database passwords with characters such as a slash. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- A validation error names the right field, even one called `query` or `body`. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- When too many key checks wait, the API says when to retry and logs one short warning. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- The TypeScript client no longer fails after a successful delete. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- A malformed tenant ID is refused as invalid input instead of causing a server error or "not found". [#229](https://github.com/cbtw-apac/HarborRAG/pull/229)
- When a database role or privilege stops a migration, `harborrag auth bootstrap-admin --migrate` says why and what to do, instead of "Internal server error". [#229](https://github.com/cbtw-apac/HarborRAG/pull/229)
- `acl canary-reset` stops before it revokes any key when a test source is still ingesting. [#238](https://github.com/cbtw-apac/HarborRAG/pull/238)
- A failed `acl canary-reset` prints the warnings it logged, such as the ID of a key it could not revoke. [#238](https://github.com/cbtw-apac/HarborRAG/pull/238)
- `acl canary-reset` no longer accepts old text from the index that only contains the new text. [#238](https://github.com/cbtw-apac/HarborRAG/pull/238)
- `acl canary-reset` deletes a removed source's files even when the removal takes too long. [#238](https://github.com/cbtw-apac/HarborRAG/pull/238)
- Local commands run for a user ID that has no name, as in some containers. [#238](https://github.com/cbtw-apac/HarborRAG/pull/238)
- The API opens one connection pool for permission lookups instead of two. [#243](https://github.com/cbtw-apac/HarborRAG/pull/243)
- Many searches at once on a slow database no longer make key checks fail, over HTTP or MCP. [#243](https://github.com/cbtw-apac/HarborRAG/pull/243)
- `/readyz` checks the databases the API really uses, even if the environment changed after it started. [#243](https://github.com/cbtw-apac/HarborRAG/pull/243)

#### harborrag-adapters

- A source or project that is being removed takes no new access grant. [#182](https://github.com/cbtw-apac/HarborRAG/pull/182)
- Purging a connection waits for all cleanup workers to finish, then deletes the finished jobs, their manifests and the connection’s summary state. [#209](https://github.com/cbtw-apac/HarborRAG/pull/209)
- Starting against a Qdrant server that refuses, does not answer or rejects the API key now fails with HarborRAG's storage error instead of the Qdrant client's own. [#210](https://github.com/cbtw-apac/HarborRAG/pull/210)
- A cleanup whose worker crashed is picked up by another worker after an hour, so a connection removal no longer stays stuck. [#227](https://github.com/cbtw-apac/HarborRAG/pull/227)
- Purging a connection also removes its failure records and what was left of its summaries. [#227](https://github.com/cbtw-apac/HarborRAG/pull/227)
- Purging a connection also deletes the summaries written about its documents, unless another connection shares them. Older and partial summaries remain. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)
- An ingestion of a local folder that HarborRAG may not read fails at once instead of retrying for minutes. [#230](https://github.com/cbtw-apac/HarborRAG/pull/230)
- Graph readers can see their own tenant's record. [#229](https://github.com/cbtw-apac/HarborRAG/pull/229)
- A graph label check that times out now says what it was reading. [#237](https://github.com/cbtw-apac/HarborRAG/pull/237)
- Filters on a number field find the passages that hold that number, whole or decimal. [#263](https://github.com/cbtw-apac/HarborRAG/pull/263)

#### harborrag-runtime

- Deleting a connection twice no longer leaves the first delete unfinished: the second returns the same `job_id`, or `409 invalid_state` when it asks for a different `purge`. [#182](https://github.com/cbtw-apac/HarborRAG/pull/182)
- A purge checks for access grants again before it removes anything, so a grant added meanwhile no longer leaves a connection with its data gone and its row stuck. [#182](https://github.com/cbtw-apac/HarborRAG/pull/182)
- One project that cannot be deleted no longer stops the recovery of every other project delete, and its job records why. [#182](https://github.com/cbtw-apac/HarborRAG/pull/182)
- A removal that loses its database connection waits for its current step to stop before another process can take over. [#182](https://github.com/cbtw-apac/HarborRAG/pull/182)
- A scheduled slot that cannot start its run because the database or Temporal is down is recorded, with the new reason `start_failed`, instead of disappearing. [#182](https://github.com/cbtw-apac/HarborRAG/pull/182)
- The MCP server closes all its connections at shutdown even when an earlier one fails to close. [#201](https://github.com/cbtw-apac/HarborRAG/pull/201)
- Deleting a connection again after a failed removal now finishes the failed cleanup before it purges, and a connection or project delete waits while a cleanup of the connection's documents keeps failing. [#209](https://github.com/cbtw-apac/HarborRAG/pull/209)
- Deleting a project no longer removes a new project that was created later with the same ID. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)
- A project that is being deleted refuses new grants and saves of the project or its connections, and deleting it again returns the same job. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)
- A project delete that an API stop interrupted during its purge is finished in the background, unless the project has a connection or a grant by then. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)
- A refused project delete names the ingestion that blocks it. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)
- An unexpected error while a connection or project is removed keeps its traceback in the log. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)
- A waiting run of a deleted schedule no longer starts a new schedule that has the same ID. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)
- Two writes of one project at the same moment answer a conflict instead of a server error. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)
- An API and a worker that import the connector file together on a fresh install no longer record a failed import. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)
- Reusing a deleted connection's ID with another source type now explains the steps that free the ID. [#266](https://github.com/cbtw-apac/HarborRAG/pull/266)
- The MCP server's database logins are checked before the first read, even when a caller skips the normal start-up. [#228](https://github.com/cbtw-apac/HarborRAG/pull/228)
- A schedule with `if_running: queue` no longer skips every slot for up to 25 hours after a slot is lost while it starts to wait. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- A database outage of up to about two hours no longer drops a waiting slot or leaves a finished run uncounted. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- One failed run counts once toward `pause_after_failures`, so it can no longer pause a schedule by itself when the count is retried. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- A run started by a deleted schedule no longer counts toward a new schedule with the same ID. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- Triggering a schedule returns the started run even when its slot cannot be recorded. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- Removing a connection also deletes the content of ingestions that stopped before they published it. [#227](https://github.com/cbtw-apac/HarborRAG/pull/227)
- Removing a connection waits for an ingestion that started just before it, and deletes the settings saved for its earlier ingestions. [#227](https://github.com/cbtw-apac/HarborRAG/pull/227)
- Secret clean-ups and audit entries that wait for a retry are no longer held up by older ones that keep failing. [#230](https://github.com/cbtw-apac/HarborRAG/pull/230)
- Creating or reissuing an admin key reports the key when only closing the database fails. [#229](https://github.com/cbtw-apac/HarborRAG/pull/229)
- A worker that refuses its settings no longer starts exporting telemetry first. [#237](https://github.com/cbtw-apac/HarborRAG/pull/237)
- `acl canary-reset` stops when the connector file you named is missing, instead of using `docs`. [#238](https://github.com/cbtw-apac/HarborRAG/pull/238)
- A removed setting stops the start whatever its letter case, and also when it is passed by its full name. [#240](https://github.com/cbtw-apac/HarborRAG/pull/240)

#### harborrag-mcp-server

- An MCP call refused during a permission outage before its tool runs now counts as a tool-call error, even when the audit trail cannot be written. [#202](https://github.com/cbtw-apac/HarborRAG/pull/202)
- Tenant IDs with an invisible or control character are refused the same way on HTTP, MCP, the CLI and `bootstrap-admin`, instead of answering as an outage or running in a stripped tenant. [#210](https://github.com/cbtw-apac/HarborRAG/pull/210)
- The auth failure metric counts a refused key once, and counts a key check that broke as a server error. [#228](https://github.com/cbtw-apac/HarborRAG/pull/228)
- A server started from a checkout works when the Qdrant ports have been changed. [#228](https://github.com/cbtw-apac/HarborRAG/pull/228)
- A server with a missing or unusable database URL, or an unusable tool configuration, prints the reason instead of a traceback. [#228](https://github.com/cbtw-apac/HarborRAG/pull/228)
- A server that cannot use a database or Qdrant URL no longer prints a part of it, which could be the password. [#228](https://github.com/cbtw-apac/HarborRAG/pull/228)
- The Explorer refuses a call that names no tenant from a key whose grants reach every tenant, as the reader server does, instead of searching the key's own tenant. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- An Explorer call refused before a reader tool runs, for its arguments, its caller or its tenant, now counts as a tool call, is audited and leaves an access decision record, so a permission outage there reaches the error alert. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- A key that could not be checked because too many key checks were waiting gets `503` with `Retry-After` on every route, instead of a `401` that tells the client its key is invalid. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- A call of an unknown tool on `/mcp` is counted and audited, and each key's `GET /api/tools` leaves an access decision record, a refused one included. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- A tool call cancelled while its audit line is written leaves exactly one completion line, and one cancelled during its access check is no longer recorded as allowed. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- A failing metrics instrument no longer changes a call's answer or costs it its audit line, and a tool name UTF-8 cannot encode answers `422` instead of `500`. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)

#### Deployment

- New alert *Ingestion worker down*. The other sync and schedule alerts read what the worker reports, so a stopped worker silenced them. [#182](https://github.com/cbtw-apac/HarborRAG/pull/182)
- The *Sync missed or stale* alert and the *Stale schedules* panel follow each schedule's own period. Weekly and weekday schedules, and schedules that are new or were just resumed, no longer raise false alarms. Schedules that run less than weekly are not covered. [#182](https://github.com/cbtw-apac/HarborRAG/pull/182)
- `dev.sh` reads the local source folder and the passwords it generates from lines with `export` or spaces around `=`. [#238](https://github.com/cbtw-apac/HarborRAG/pull/238)

#### harborrag-engine

- The graph no longer stores or returns source links that are not web pages, such as `javascript:` and `s3://` links. [#229](https://github.com/cbtw-apac/HarborRAG/pull/229)
- An access check that fails unexpectedly is recorded as unavailable, no longer as allowed. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- The list of grants offers a next page only when it holds a grant the caller may see. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- An admin whose key is revoked during a change gets the usual `401` message. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)
- The access log no longer counts a request cancelled before its key was checked as an outage, and a task that outlives its request no longer changes that request's record. [#229](https://github.com/cbtw-apac/HarborRAG/pull/229)
- `labels verify` reports each unlabelled graph record once. [#237](https://github.com/cbtw-apac/HarborRAG/pull/237)
- A number sent for a text field, such as a page ID, is refused with a hint instead of finding nothing. [#263](https://github.com/cbtw-apac/HarborRAG/pull/263)
- Search and chat work for tenant IDs longer than 100 characters. [#263](https://github.com/cbtw-apac/HarborRAG/pull/263)

#### harborrag-core

- `acl canary-reset` says how to give its admin user the rights it needs. [#238](https://github.com/cbtw-apac/HarborRAG/pull/238)
- Citations no longer show a link that uses a backslash to reach an object store. [#264](https://github.com/cbtw-apac/HarborRAG/pull/264)

### Security

#### harborrag-engine

- Citation locators that retrieval returns keep only the web page they link to, never a signature, a session ID, credentials, or an `s3://` or `file://` address. [#193](https://github.com/cbtw-apac/HarborRAG/pull/193)

#### harborrag-app

- Citation links in search results, passages read by ID and chat answers keep only the web page they point to, never a signature or credentials, and a link to an object store is left out. [#195](https://github.com/cbtw-apac/HarborRAG/pull/195)

#### harborrag-adapters

- A model provider's error message no longer reaches Langfuse or other telemetry unless outputs are logged, because it can quote the prompt. [#202](https://github.com/cbtw-apac/HarborRAG/pull/202)
- The `pypdf` version HarborRAG locks for reading PDFs no longer lets a crafted file use excessive memory. [#241](https://github.com/cbtw-apac/HarborRAG/pull/241)

#### harborrag-mcp-server

- A value sent to an Explorer tool, a tool name the server does not serve, and an unexpected error's own text no longer reach traces or logs. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)
- During a permission outage, a made-up key that starts with a real key's ID no longer spends that key's request limits. [#214](https://github.com/cbtw-apac/HarborRAG/pull/214)

## [2.0.1] - 2026-12-30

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
