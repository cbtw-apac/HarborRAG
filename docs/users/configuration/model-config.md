# Model Configuration

The model catalog, [`config/models/models.yaml`](../../../config/models/models.yaml),
says which models HarborRAG calls and how to reach them. Most setups keep it and set a
few variables in `env/.env.models`; `HARBORRAG_MODEL_CONFIG_PATH` selects another file.

| Family | Catalog section | What it does |
| --- | --- | --- |
| Chat | `chat` | Writes answers, and extracts entities and summaries for the knowledge graph |
| Embedding | `embed` | Turns text into vectors, the numbers that semantic search compares |
| Reranking (optional) | `rerank` | Reorders search results by how well they answer the question |

In each section, a **logical model**, such as `primary`, is the name the application
asks for. A **deployment** is one concrete provider model behind it, with credentials
and verified capabilities; a logical model may have several, plus aliases and fallbacks.

## The shipped catalog

The shipped catalog defines one `primary` logical model per family, each with its own
model name and key. All call one OpenAI-compatible endpoint: `https://api.openai.com/v1`
unless `HARBORRAG_URL` names another, such as a LiteLLM proxy gateway.

1. Create `env/.env.models` from `env-example/.env.models.example`.
2. Set the required `HARBORRAG_CHAT_MODEL`, `HARBORRAG_CHAT_API_KEY`,
   `HARBORRAG_EMBED_MODEL` and `HARBORRAG_EMBED_API_KEY`. Optionally set
   `HARBORRAG_URL`, `HARBORRAG_EMBED_PROVIDER`, `HARBORRAG_RERANKER_MODEL` and
   `HARBORRAG_RERANKER_API_KEY`.
3. [Check the catalog](#check-a-catalog-before-you-use-it), then recreate the API,
   worker and MCP server containers.

[Model endpoint environment](config-file-reference.md#model-endpoint-environment)
describes each variable. References expand eagerly, so a missing embedding model name
fails at load time even if you only chat.

Do not confuse `HARBORRAG_EMBED_MODEL` with `HARBORRAG_EMBEDDING_MODEL`. The first is
the endpoint's name for the embedding model. The second, which you rarely need, selects
a logical model of the catalog's `embed` section, such as `primary`.

- **Chat** uses the `direct_sdk` backend (the only one topology extraction accepts)
  with one `provider: openai_compatible` deployment; `chat.security.allowed_providers`
  is `[openai, openai_compatible]`. It does not declare `reasoning_effort`: given one, a
  Claude model behind a gateway answers in prose instead of the JSON schema that
  topology extraction and graph summaries need.
- **Embedding** expects 1536-dimension vectors (OpenAI's `text-embedding-3-small`,
  Cohere's embed v4). The embedding space is named after `HARBORRAG_EMBED_MODEL`.
- **Reranking** is off until `HARBORRAG_RERANKER_MODEL` names a model, then used when
  [`retrieval.rerank`](runtime-settings.md#rerank-chat-retrieval) is on.

> **Changing the embedding model needs a re-index.** Vectors written by the previous
> model have the same 1536 dimensions, so nothing reports an error: retrieval quality
> drops without warning until every connection is re-ingested in `force` mode, for
> example with `harborrag ingestions start default/harborrag-workspace --mode force`.

### Use another OpenAI-compatible endpoint

Set `HARBORRAG_URL` to the endpoint's base URL (the address before its
`/chat/completions` and `/embeddings` paths), and use that endpoint's keys and model
names as listed at its `/models` path, without a provider prefix such as `openai/`.
HarborRAG does not run a gateway such as a LiteLLM proxy; see
[LiteLLM Proxy Server](https://docs.litellm.ai/docs/simple_proxy).

```text
HARBORRAG_URL=https://gateway.example.com
HARBORRAG_CHAT_MODEL=<the gateway's chat model name>
HARBORRAG_CHAT_API_KEY=<gateway key>
HARBORRAG_EMBED_MODEL=<the gateway's embedding model name>
HARBORRAG_EMBED_API_KEY=<gateway key>
```

Every family uses this endpoint; for separate endpoints, give each deployment its own
`api_base` in your own catalog. The embedding model must write 1536-dimension vectors,
or the catalog's `expected_dimensions` must change with it.

### Send Cohere embeddings and reranking through a gateway

For a Cohere embedding model, set `HARBORRAG_EMBED_PROVIDER=cohere` so HarborRAG sends
Cohere's `input_type`: `search_query` for questions, `search_document` for chunks. Leave
it out for an OpenAI model: `input_type` is not part of OpenAI's embeddings API.

To rerank chat passages, set `HARBORRAG_RERANKER_MODEL` to the gateway's rerank model
name and `HARBORRAG_RERANKER_API_KEY` to its key. The key is required, even for a
gateway that accepts rerank calls without one: the shipped catalog reranks through
LiteLLM's Cohere route, which given a blank key would send an ambient `COHERE_API_KEY`,
`CO_API_KEY` or `LITELLM_PROXY_API_KEY` to the gateway. With the model set and the key
blank, retrieval refuses to connect with
`HARBORRAG_RERANKER_API_KEY is empty, and the rerank model needs it`; the MCP server
stops at startup, and the API fails each search and chat request. All three keys may be
the same gateway key.

Rerank calls go to `/v1/rerank` under `HARBORRAG_URL`. A URL that already ends in
`/v1`, such as the default `https://api.openai.com/v1`, does not get a second one.

## Call a provider directly

To call a provider through its own API, write deployments that name the provider, list
it in the family's `security.allowed_providers`, and keep its key in an environment
variable. Every family the application uses needs a section: `chat` for answers,
`embed` for ingestion and retrieval, and `rerank` only for reranking. The smallest chat
family that calls OpenAI directly:

```yaml
chat:
  default_model: primary
  backend:
    type: direct_sdk
  security:
    allowed_providers: [openai]
  models:
    primary:
      deployments:
        - name: openai-primary
          provider: openai
          model: openai/REPLACE_WITH_CHAT_MODEL
          api_key: ${OPENAI_API_KEY}
          capabilities:
            streaming: true
            structured_output: true
            json_mode: true
            tools: true
```

[`models.production.example.yaml`](../../../config/models/models.production.example.yaml)
routes chat across two `azure_openai` deployments with an Anthropic fallback, embeds
with Azure OpenAI, and reranks with Amazon Bedrock with a Cohere fallback. It reads
`AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_VERSION`,
`ANTHROPIC_API_KEY`, `COHERE_API_KEY` and `AWS_REGION`. The commented
`HARBORRAG_CHAT_*` and `HARBORRAG_EMBED_*` examples in `env-example/.env.models.example`
are for such a catalog; they stay commented because the shipped catalog uses the same names.

## Environment and secret references

- `${NAME}` is required and expands while the catalog loads, so a missing variable
  fails validation before any provider call. `${NAME:-default}` supplies a default; use
  it only for values that are not secret. The shipped rerank section reads
  `${HARBORRAG_RERANKER_API_KEY:-}` only so the key may stay unset while reranking is off.
- The loaders do not read `.env` files: export the variables, pass the file with
  `uv run --env-file`, or use a secret manager. In Python, a `SecretResolver` and
  `overrides` also apply; see [Load a family from Python](#load-a-family-from-python).

## What the catalog refuses

The loader and model clients refuse values that would fail silently or misroute a key.

| Case | What happens |
| --- | --- |
| Duplicate or unknown keys | A key written twice in one mapping is refused, in YAML and JSON. A catalog with a `chat`, `embed` or `rerank` section may hold no other top-level key, so a misspelled section fails instead of turning its family off; for example `model configuration has unknown top-level key(s): profiles`. |
| Padding and line breaks | `api_key`, `model`, `api_base`, `deployment_name` and an embedding model's `embedding_space` are trimmed, so a trailing carriage return from Windows line endings names the same embedding space. A line break inside one of these values is refused, naming the field. A model name or embedding space that is blank after trimming fails at load. |
| Blank keys | A deployment whose `api_key` is empty or only whitespace is refused when its client is built, with `openai_compatible deployment 'openai-compatible-chat' has an empty api_key; set the variable it reads`. Otherwise LiteLLM would send an ambient key, such as `OPENAI_API_KEY` or `COHERE_API_KEY`, to the endpoint. This applies to every chat, embedding and rerank provider, `litellm_proxy`, `vllm` and `infinity` included. A rerank key is also checked when retrieval connects, by `harborrag doctor` and by `validate --family rerank`, naming the empty variable, such as `HARBORRAG_RERANKER_API_KEY`. The `litellm_proxy` backend's `chat.backend.proxy.api_key` is trimmed too and must not be empty; it fails at load. |
| Absent keys | A deployment of `openai_compatible`, `litellm_proxy`, `vllm`, `infinity`, `ollama` or `custom` without `api_key` (for a server that takes no key) sends the fixed, public placeholder `harborrag-no-api-key`, so LiteLLM never sends an ambient key such as `OPENAI_API_KEY`, `HOSTED_VLLM_API_KEY` or `LITELLM_PROXY_API_KEY` there. A server that needs a key answers `401`: set its `api_key`. Providers that take ambient credentials, such as `bedrock`, are not changed, so a `custom` deployment that reaches Amazon Bedrock uses the `bedrock` provider. LiteLLM's Ollama model lookup still sends `OLLAMA_API_KEY` to `OLLAMA_API_BASE` (`http://localhost:11434` unless set), which no deployment setting reaches, so leave `OLLAMA_API_KEY` unset for the API, the workers and the MCP server. |
| Plain-HTTP endpoints | While a family's `security.require_https_for_remote_endpoints` is on (the default), an `api_base`, `chat.backend.proxy.api_base` included, must use `https://` unless its host is `localhost`, a loopback address, or a name a container runtime gives the machine it runs on: `host.docker.internal`, `gateway.docker.internal`, `host.lima.internal` or `host.containers.internal`. A worker in a container therefore reaches Ollama or LM Studio on the developer's machine at `http://host.docker.internal:11434` without changing the setting. HarborRAG trusts these names as written and does not look them up. Where the runtime does not define one, such as Kubernetes or Docker Engine on Linux without `extra_hosts`, the network's DNS answers for it, so don't use them there. To call another machine over plain HTTP, turn the setting off in that family's `security` and list the hosts the family calls in `security.allowed_base_url_hosts`. Once that list is set, every deployment of the family must use a listed host, local ones included. |
| Credential headers | A header whose name contains `key`, `token`, `auth`, `secret`, `signature` or `cookie`, in any case, is a credential: its value is masked in printed and rendered configuration. Request headers with such a name, for example `X-Goog-Api-Key`, `Idempotency-Key` or `X-CSRF-Token`, are refused unless `security.allow_request_auth_headers` is on; the `litellm_proxy` chat backend always refuses them. |

## Check a catalog before you use it

`validate` checks structure and variable resolution without calling a provider; it
does not prove that a key or model name works.

```bash
uv run --env-file env/.env.models \
  python -m harborrag_adapters.models validate config/models/models.yaml --family chat
```

You should see `valid chat configuration: config/models/models.yaml`. Run it with
`--family embed` too, and with `--family rerank` once `HARBORRAG_RERANKER_MODEL` is set;
with reranking off, it exits 2 with `String should have at least 1 character`.

`explain` prints a family's resolved configuration as JSON; `render` prints a sanitized
copy as JSON or YAML (`--format`, `--output`). Both accept a blank key.

```bash
uv run --env-file env/.env.models \
  python -m harborrag_adapters.models explain config/models/models.yaml --family embed

AWS_REGION=us-east-1 COHERE_API_KEY=placeholder \
  uv run python -m harborrag_adapters.models render \
    config/models/models.production.example.yaml --family rerank --format yaml
```

`harborrag doctor`'s `models catalog` check fails on a catalog the loader refuses and
names each blank `${NAME}` variable, such as `HARBORRAG_CHAT_API_KEY is blank`. It skips
a reference with a default, such as `${HARBORRAG_RERANKER_API_KEY:-}`, but once
`HARBORRAG_RERANKER_MODEL` is set it fails on a blank reranker key, with
`HARBORRAG_RERANKER_API_KEY is empty, and the rerank model needs it`. `validate` refuses
the same within its family (`--family rerank` for the reranker key), prints
`configuration error: <message>` and exits 2.

## How the application uses the catalog

The runtime loads the `chat` family once and serves the API and the CLI through
`HarborRAG.chat`. Callers may pick a logical model ([Chat models](../chat/models.md)),
never a deployment, credential, base URL, header, tool definition or provider-specific
parameter. Prompt templates (`default`, `concise`) are separate; see
[Chat](../chat/README.md).

## Reliability and safety controls

| Area | What to know |
| --- | --- |
| Supported controls | Timeouts, staged retry and failover, routing, circuit breakers, per-deployment concurrency, caching, singleflight, budgets, health state, connection pools, observability, and provider and base-URL allowlists. Chat also selects the `direct_sdk`, `litellm_router` or `litellm_proxy` transport |
| Capabilities | Declare only those verified for the concrete provider model |
| Embedding fallbacks | Keep them in the same embedding space and dimension |
| Opt-ins | Enable custom providers, endpoint hosts, request auth headers, sensitive caching, and prompt and response logging only deliberately |
| Telemetry | Chat observations in Langfuse carry the caller's `key_id`, the public ID of the HarborRAG key, never the key. LiteLLM proxy metadata carries it too. A deployment that sets its own `privacy.metadata_allowlist` must add `key_id` to see it |
| Tenants | Keep tenant identifiers in request metadata when tenant-isolated cache, budget or routing features require them |
| Budget windows | `rpm_limit`, `tpm_limit`, `daily_cost_usd` and `monthly_cost_usd` are counted per process: with several workers, each one can use the whole budget, so size the limits per worker. Startup logs a warning when budgets run beside Redis-backed services |
| Cost per request | `max_request_cost_usd` needs a cost estimator supplied in code. Set in YAML alone, the client refuses to start |
| Credentials | Keep them out of committed YAML, headers, fixtures and rendered output |

For paid, credentialed checks, use the model smoke scripts in
[Real-system smoke checks](../../developers/testing/README.md#real-system-smoke-checks).

## Load a family from Python

Install `harborrag-adapters[llm]` outside the repository's environment. Embedding and
reranking use `HarborEmbedClientConfig`/`HarborEmbedClient` and
`HarborRerankClientConfig`/`HarborRerankingClient`. `from_dict(...)` takes a mapping,
a `SecretResolver` can supply secrets, and `from_file`/`from_dict` take `overrides`
(nested mappings merge; lists and scalars replace).

```python
from harborrag_adapters.models.chat import ChatClientFactory, HarborChatClientConfig

config = HarborChatClientConfig.from_file("config/models/models.yaml")
with ChatClientFactory.create(config) as client:
    print(client.chat([{"role": "user", "content": "Summarize HarborRAG."}]).text)
```
