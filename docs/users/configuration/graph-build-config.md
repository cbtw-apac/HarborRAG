# Graph Build Configuration

[`config/graph/build.yaml`](../../../config/graph/build.yaml) controls how HarborRAG
builds its knowledge graph of documents, sections and LLM-extracted entities: runtime
limits, parent-node summaries, extraction vocabularies (ontologies) and tenant policy.
The file is optional. The runtime reads it from `HARBORRAG_GRAPH_BUILD_CONFIG_PATH`
(default `config/graph/build.yaml`). If that is unset and the file is missing, built-in
defaults apply, and they make no LLM calls. A set path that does not exist is an error.

> **No operator entry point yet.** The CLI, HTTP API and MCP tools do not apply this
> file; nothing calls the runtime functions that write its policy to the control
> database (`harborrag_runtime/topology/operations.py`). Per-tenant graph settings live
> only in its `tenants:` blocks, not in runtime settings, so `harborrag settings import`
> and `/v1/admin/settings` do not change them.

## File layout

The shipped file. Quote money values to keep their exact decimal value; unknown and
duplicate keys are rejected at load time.

```yaml
runtime:
  operation_timeout_seconds: 180.0
  llm_operation_cost_usd: "0.01"
  derived:
    enabled: true
summarization:
  enabled: false
  task_queue: harborrag-summaries
  debounce_seconds: 5
  max_wait_seconds: 60
  tenant_enabled: false
  max_description_tokens: 512
  budget:
    max_calls_per_document: 256
  input:
    max_children_per_call: 8
    max_bytes_per_call: 24000
    max_tokens_per_call: 6000
tenants:
  - tenant_id: DEFAULT
    mode: llm
    budget:
      max_concurrency: 2
      daily_token_cap: 200000000
      daily_cost_usd: "15.00"
    sources:
      - source_scope_id: harborrag-docs
```

## Tenants and sources

Each `tenants` entry sets the graph policy of one tenant and its sources. A source is
named by its source scope ID, the stable ID of the content one ingestion source covers.

| Key | Default | Meaning |
| --- | --- | --- |
| `tenant_id` | required | Tenant the entry applies to |
| `mode` | `deterministic` | `llm` turns on entity extraction with the chat model; `deterministic` leaves it off |
| `prohibited` | `false` | Forbid LLM extraction for the tenant, whatever `mode` and its sources say |
| `spending_paused` | `false` | Refuse new LLM calls for the tenant until it is unpaused |
| `budget.max_concurrency` | `4` | Concurrent LLM jobs |
| `budget.daily_token_cap` | `2000000` | Tokens per day |
| `budget.daily_cost_usd` | `"10"` | Spending per day |
| `sources[].source_scope_id` | required | Source the entry applies to |
| `sources[].enabled` | `true` | Build the graph for this source |
| `sources[].model` | `primary` | Logical chat model of `config/models/models.yaml` used for extraction |
| `sources[].ontology` | none | Ontology name from `ontologies:` ([Extraction vocabularies](#extraction-vocabularies)) |
| Facets | none | Filterable facts of an entity card, also declared per source ([Facets](../detailed-guides/mcp-server/search-and-explorer.md#facets-the-filterable-part-of-a-card)) |


## Summarization

| Key | Meaning |
| --- | --- |
| `enabled` | Writes summary cards for parent nodes from their children's content |
| `tenant_enabled` | Lazy, on-demand tenant-level summaries. Opt-in |
| `model` | Logical chat model for summaries. Omit it to use the default model of `config/models/models.yaml` |
| `max_description_tokens` | Size of each generated summary |
| `budget.max_usd_per_run` | Stops the run once crossed. Needs pricing on the model deployment |
| `budget.max_calls_per_document` | Upper bound of summarization calls per document |
| `input.max_children_per_call` | Children one summarization call reads at most |
| `input.max_bytes_per_call`, `input.max_tokens_per_call` | Size of the child content one call reads at most |

## Extraction vocabularies

An ontology is the closed set of entity types and relation predicates the LLM may emit.
It becomes literal enums in the structured-output JSON schema, so the model cannot return
an unlisted type. The shipped `build.yaml` selects none. To use one, such as
[`config/graph/ontologies/example.yaml`](../../../config/graph/ontologies/example.yaml),
name it under `ontologies:` (relative to `build.yaml`) and set `ontology:` on a source:

```yaml
ontologies:
  example: ontologies/example.yaml
tenants:
  - tenant_id: DEFAULT
    mode: llm
    sources:
      - source_scope_id: harborrag-docs
        ontology: example
```

A source that names an ontology missing from `ontologies:` fails validation. Changing an
ontology changes the extraction profile fingerprint, so the affected documents are
extracted again instead of mixing two vocabularies.

## Check the file

Load the file with the runtime's own loader, from the root of a repository checkout:

```bash
uv run python -c "from harborrag_runtime.config import load_graph_build_config as load; print([t.tenant_id for t in load('config/graph/build.yaml').tenants])"
```

For the shipped file it prints `['DEFAULT']`; pass another path to check another file.
An invalid file raises `GraphBuildConfigurationError`, naming the file and each failing
key with its problem, such as `runtime.bogus_key` and `Extra inputs are not permitted`.
