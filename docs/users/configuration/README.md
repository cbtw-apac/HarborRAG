# Configuration

This section is for operators who change what HarborRAG ingests, which models it calls,
or how it parses, chunks and searches documents. Configuration lives in three places:

| Place | Holds | Changed by |
| --- | --- | --- |
| YAML files under `config/` | What to do: sources, parsers, chunking, models, the knowledge graph, MCP tools. Values only; secrets are named by their environment variable | Editing the file, then restarting |
| Environment files in `env/` | Secrets and service addresses. Git-ignored; `scripts/deployment/dev.sh bootstrap` creates them from the templates in `env-example/` | Editing the file, then recreating the container; it reads `env/` files only when created, so a restart is not enough |
| Runtime settings | Keys an administrator changes while HarborRAG runs, stored in the control database (HarborRAG's own state) | HTTP or the `harborrag settings` commands |

## Pages in this section

| Page | Covers |
| --- | --- |
| [Connector Configuration](connector-config.md) | Data sources in `config/sources/connectors.yaml` and each provider's options |
| [Parser Configuration](parser-config.md) | How PDFs, Office files and images become text; the OCR server |
| [Chunking Configuration](chunking-config.md) | Chunk sizes, per-source profiles, splitting oversized code and prose |
| [Graph Build Configuration](graph-build-config.md) | Entity extraction, summaries and per-tenant graph budgets |
| [Model Configuration](model-config.md) | Chat, embedding and reranking models and the LiteLLM gateway |
| [Runtime Settings](runtime-settings.md) | Settings you change without a restart, over HTTP or with `harborrag settings import` |
| [Engine Configuration](config-file-reference.md) | Every `HARBORRAG_*` environment variable the worker, API and MCP server read |
| [Tenant and Workspace Status](workspace-mode.md) | Tenants, projects and their limits |

Chat prompts are covered in [Chat](../chat/README.md).

## The `config/` folder

| Folder | Files | Page |
| --- | --- | --- |
| `config/` | `temporal.yaml`; optional, git-ignored `settings.yaml` that seeds runtime settings on first start | [Temporal Configuration](../../../deploy/temporal/README.md), [Runtime Settings](runtime-settings.md#seed-file-and-drift) |
| `config/sources/` | `connectors.yaml`, `connectors.example.yaml`, `schedules.example.yaml` (copy to git-ignored `schedules.yaml`) | [Connector Configuration](connector-config.md), [Scheduled Ingestion](../scheduled-ingestion.md) |
| `config/ingestion/` | `parsers.yaml`, `chunking.yaml` | [Parser Configuration](parser-config.md), [Chunking Configuration](chunking-config.md) |
| `config/graph/` | `build.yaml`, `ontologies/example.yaml` | [Graph Build Configuration](graph-build-config.md) |
| `config/models/` | `models.yaml`, `models.production.example.yaml` | [Model Configuration](model-config.md) |
| `config/mcp/` | `server.yaml`, `keys.example.yaml` (copy to git-ignored `keys.yaml`) | [Configure MCP tools](../detailed-guides/mcp-server/tool-configuration.md), [Tenant-bound reader keys](../detailed-guides/mcp-server/server-operations.md#tenant-bound-reader-keys-and-shared-corpus-access) |

- Compose mounts `config/` read-only into the API, worker and MCP server. Each process
  reads its files at start: restart it after an edit (no image rebuild).
- `*.example.yaml` files and `env-example/` templates are never loaded: copy them, or
  pass their paths explicitly.
- `config/ingestion/parsers.yaml` keeps inactive alternatives as commented blocks,
  because its bytes are part of the processing identity.
- Each file's location is a setting, such as `HARBORRAG_PARSER_CONFIG_PATH`
  ([Engine Configuration](config-file-reference.md)).

## Change a setting

| To change | Edit | Then |
| --- | --- | --- |
| Model endpoint URL, key or model names | `env/.env.models` | Recreate the API, worker and MCP server containers ¹ |
| Models per family, or their provider | `config/models/models.yaml` | Restart the API, worker and MCP server |
| Connector token or password | `env/.env.connector` | Recreate the worker container; its next run reads the new value |
| Which sources are ingested; a source's URL or folder | First start: `config/sources/connectors.yaml` + `env/.env.connector`. Later: `harborrag connections create`/`update`, or the API | See [Connections](../connections.md) ² |
| PDF and image parsing; OCR server | `config/ingestion/parsers.yaml`; `HARBORRAG_OCR_SERVER_URL` in `env/.env.parser` | Restart API and worker for the YAML ³; recreate the worker container for the variable |
| Chunk sizes and profiles | `config/ingestion/chunking.yaml` | Restart API and worker ³ |
| Per tenant, project or connection: retrieval size, reranking, capture limits, chunk size/overlap, embedding batch size, ingestion concurrency/timeouts/attempts/batch size | A runtime setting: HTTP, `harborrag settings set` or `harborrag settings import` | Nothing ([Runtime Settings](runtime-settings.md)) |

1. A new embedding model needs a re-index
   ([Model Configuration](model-config.md#the-shipped-catalog)).
2. The CLI writes connections only once `HARBORRAG_CONTROL_DB_URL` points it at the
   stack's Postgres ([details](../cli-reference/README.md#run-from-a-repository-checkout)).
3. Parser changes reprocess each connection's documents on its next sync. Chunking
   changes re-chunk documents on their next ingestion.

`harborrag doctor` validates the connector, parser, chunking and model files and names
any blank variable the model catalog or an enabled remote connector needs. The `dev.sh`
commands are in [Checkout quick start](../../developers/checkout-quick-start.md).

### Which environment files the CLI loads

From a checkout, the CLI loads `env/.env.connector`, `env/.env.parser`,
`env/.env.models`, and some variables from two more files. Exported variables win.

- `env/.env.database`: MinIO credentials, `HARBORRAG_LOCAL_SOURCE_ROOT`, an uncommented
  `HARBORRAG_CONTROL_DB_URL` and its matching `HARBORRAG_SECRETS_ENCRYPTION_KEY`.
- `env/.env.api`: `HARBORRAG_CORPUS_ACCESS_MODE`, `HARBORRAG_CORPUS_SHARED_TENANT_ID`,
  `HARBORRAG_TENANT_ID` (the CLI's last default tenant).

[Deployment](../../developers/deployment/README.md) lists the files each service reads.
