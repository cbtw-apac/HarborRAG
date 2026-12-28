# Tenant and Workspace Status

A tenant keeps one team's or customer's data separate from every other. Each CLI command,
SDK call, HTTP request and MCP tool call acts in one tenant, and the caller needs
permission for it. The most common change is to pass the tenant explicitly, for example
`harborrag chat "..." --tenant tenant-1`, or to set the default tenant of the API, workers
and CLI with `HARBORRAG_TENANT_ID=tenant-1` (default `DEFAULT`). How isolation works
inside HarborRAG is in [Tenant Isolation](../../developers/architecture/tenant-isolation.md).

| Task | Where to start |
| --- | --- |
| Set up a tenant | [Choose an ID](#choose-a-tenant-id) and [onboard the tenant](#onboard-a-tenant) |
| Send a request in the right tenant | [Find the tenant input for your interface](#where-each-surface-takes-its-tenant) |
| Require credentials on the API | [Configure API authentication](#configure-api-authentication) |
| Decide who can search a tenant's documents | [Read access inside a tenant](#read-access-inside-a-tenant) |
| Check that tenants stay isolated | [Verify isolation in both directions](../../developers/architecture/tenant-isolation.md#verify-isolation-in-both-directions) |
| Plan a deployment | [Production readiness checklist](../../developers/architecture/tenant-isolation.md#production-readiness-checklist) |
| Diagnose unexpected results | [Troubleshooting](#troubleshooting) |

## Terms

- **Tenant**: the top-level data and policy boundary (`tenant_id`). Data in one tenant is
  invisible from every other. A new install has one tenant, `DEFAULT`.
- **Principal**: the user, service or runtime acting. `AccessContext` binds one
  `principal_id` to one `tenant_id`.
- **Project**: a named group of connections inside a tenant, such as `default`.
- **Connection**: one data source in a project. The HTTP API and the `harborrag`
  commands name it by its connection ref, `PROJECT_ID/CONNECTION_ID`; the Python SDK and
  the schedules declared in `config/sources/schedules.yaml` name it by its `source_key`,
  such as `demo/handbook`. See [Connections](../connections.md#terms-used-on-this-page).
- **Workspace**: control-plane wording for a tenant's settings, members, providers and
  projects. There are no workspace profiles: no searched `.harbor` directory and no
  `harborrag workspace use` command.

## Choose a tenant ID

Use a portable ID that works in every built-in backend: 1 to 128 ASCII letters, digits,
`.`, `_` or `-`, starting with a letter or digit (`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`),
such as `engineering`, `tenant-7` or `acme.prod`. Put no secret or personal data in it; it
appears in logs, metrics and store names. IDs are compared exactly and are case-sensitive.
`DEFAULT` is fine for local development; use explicit, stable IDs for shared environments.

Choose the ID in an identity or deployment control plane, not from a free-form
organization name, and keep your own registry of ID, display name, owners, principals,
environment, retention and lifecycle state. Renaming a tenant does not migrate records,
vector collections, graph nodes, chat sessions or model-policy state.

## Configure the runtime fallback

`HARBORRAG_TENANT_ID` (default `DEFAULT`) is the one default tenant of the API, the
workers and the CLI. It is a fallback, not a workspace selector: pass the tenant
explicitly whenever isolation matters. It also names the tenant that
`config/sources/connectors.yaml` is imported into, once, on a fresh install. Changing it
does not migrate data. See [Engine and ingestion runtime configuration](config-file-reference.md).

`EngineConfig.tenant` is only a diagnostics label. It does not build an `AccessContext`,
fill model request metadata, or override the tenant at an application boundary.

### Where each surface takes its tenant

| Surface | Tenant input | Default | Authorization |
| --- | --- | --- | --- |
| CLI | `--tenant` | `HARBORRAG_TENANT_ID`, else the profile's `tenant`, else the `HARBORRAG_TENANT_ID` line of the checkout's `env/.env.api`, else `DEFAULT` | Acts as `cli:<os-user>` with the `owner` role in every tenant; checks no bearer-token grant, and asks before a write into a tenant with no data. |
| Python SDK ingestion and retrieval | `AccessContext.tenant_id` | None; required | The embedding application must authenticate and authorize the principal before it builds the context. |
| `/v1` HTTP API | The credential's tenant grant; the `X-Tenant-Id` header picks one when the credential holds several | The credential's only tenant; `HARBORRAG_TENANT_ID` for a `*` grant without the header | The API checks the principal's role and tenant grants. |
| MCP tools | Top-level `tenant_id` argument | The tenant a single-tenant key or token is bound to | Authenticated transports check the token's tenant grant; a call naming another tenant is refused. |
| Runtime fallback | `HARBORRAG_TENANT_ID` or `runtime.tenant_id` | `DEFAULT` | Used only where a runtime path does not already receive a tenant. |
| Engine diagnostics | `EngineConfig.tenant` | `default` | A diagnostic label only. |

An explicit request value always wins. Changing an environment fallback does not rewrite a
CLI argument, API body, SDK context, durable workflow input or stored data. The CLI
profile (in `~/.config/harborrag/config.yaml`) is chosen only by `--profile` or
`HARBORRAG_PROFILE`; see [Global options](../cli-reference/README.md#global-options).

## Use one tenant across entry points

### CLI

Pass `--tenant` to every command of a workflow; it is the only tenant scope of a CLI
command. Connections are stored per tenant and project. Project IDs are unique across
tenants: one that another tenant uses answers `409 already_exists`, so give each tenant its
own. Connections imported from `config/sources/connectors.yaml` exist only in the import
tenant: starting `default/harborrag-workspace` with `--tenant tenant-1` answers
`422 reference_not_found`.

To ingest for another tenant, create its own project and connection. From a repository
checkout these writes refuse the local SQLite control database until
`HARBORRAG_CONTROL_DB_URL` points at the stack's Postgres; see
[Run from a repository checkout](../cli-reference/README.md#run-from-a-repository-checkout).
The first write into an empty tenant asks before it creates the tenant; answer `y`, or pass
`--yes` in a script. Write `handbook.yaml` as described under
[Manage projects and connections](../cli-reference/README.md#manage-projects-and-connections).

```bash
harborrag projects create tenant-1-demo --project-name Demo --tenant tenant-1
harborrag connections create tenant-1-demo/handbook -f handbook.yaml --tenant tenant-1
harborrag ingestions start tenant-1-demo/handbook --wait --tenant tenant-1
harborrag chat "Summarize the deployment requirements." --tenant tenant-1 -o json
```

Over HTTP, an `admin` uses `PUT /v1/admin/projects/{project_id}` and
`PUT /v1/admin/projects/{project_id}/connections/{connection_id}` with
`X-Tenant-Id: tenant-1`; see [Connections](../connections.md#before-you-start). Keep the
`ingestion_id` that `ingestions start` prints with the tenant and connection ref
(`PROJECT_ID/CONNECTION_ID`); `ingestions get`, `pause`, `resume` and `cancel` take it. A
successful ingestion can still return no results; see
[Read access inside a tenant](#read-access-inside-a-tenant).

### Python SDK

Build an `AccessContext` at the authenticated application boundary and reuse it.
`connector_name` is the connection's `source_key`, looked up in the context's tenant. For a
connection created through the API or the CLI it has the same `PROJECT_ID/CONNECTION_ID`
form as the CLI's connection ref:

```python
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessContext
from harborrag_runtime.sdk import (
    ExecutionMode,
    HarborRAG,
    HarborRAGConfig,
    IngestionRequest,
    RetrievalRequest,
)

access = AccessContext(principal_id="user-1", tenant_id=TenantId("tenant-1"))

async def index_and_search() -> None:
    config = HarborRAGConfig(execution_mode=ExecutionMode.TEMPORAL)
    async with HarborRAG(config) as harbor:
        await harbor.ingestion.run(
            IngestionRequest(access=access, connector_name="tenant-1-demo/handbook")
        )
        response = await harbor.retrieval.search(
            RetrievalRequest(access=access, query="deployment requirements", top_k=5)
        )
        print(response.results)
```

`AccessContext` enforces scope; it does not authenticate. Authenticate the caller and
authorize it for `tenant-1` before you build the context. See the
[Python SDK](../python-sdk/README.md) and, for `StorageOperationContext`,
[Tenant Isolation](../../developers/architecture/tenant-isolation.md#storageoperationcontext).

### HTTP API

The API takes the tenant from the credential. A credential that holds several tenants
names one with `X-Tenant-Id`:

```bash
curl --fail-with-body --header "Authorization: Bearer $TOKEN" \
  --header 'X-Tenant-Id: tenant-1' http://127.0.0.1:8000/v1/admin/connections
```

Without the header, such a credential gets `400 tenant_required`. A tenant the credential
does not hold gets `403 tenant_forbidden`, whatever its role. Chat requests take the
tenant the same way; the request body carries no tenant. A tenant ID is a routing label,
not a credential; never authorize a request from its claimed tenant alone.

#### Configure API authentication

Set `HARBORRAG_AUTH_MODE=hmac` for an exposed service. The API then verifies HS256-signed
JWT bearer tokens, and accepts API keys from `harborrag auth keys create` as a `reader` of
the key's one tenant (see [Tenant-bound reader
keys](../detailed-guides/mcp-server/server-operations.md#tenant-bound-reader-keys-and-shared-corpus-access)).
Such a key reads documents as its owner, so the owner's permissions decide what it cites.
Chat sessions and `Idempotency-Key` replay are keyed by the owner, not the key, so the
owner's other keys reach the same sessions. `/v1/me` and the per-second rate limit use the
key's own ID; the per-user capacity limit is shared by all of the owner's keys.

| Variable | Requirement or default | Purpose |
| --- | --- | --- |
| `HARBORRAG_ENV` | `dev`; set `prod` for production | `staging` and `prod` turn on the fail-closed checks. |
| `HARBORRAG_AUTH_MODE` | `none`; use `hmac` for an exposed service | Selects the token verifier. `oidc` is reserved but not implemented; the API refuses to start with it. |
| `HARBORRAG_AUTH_SECRET` | Required for `hmac`; at least 32 UTF-8 bytes | Verifies HS256 signatures. Load it from protected deployment configuration. |
| `HARBORRAG_AUTH_USER_ID_CLAIM` | `sub` | Signed claim that owns chat and user-scoped memory. Required in every token. |
| `HARBORRAG_AUTH_ISSUER` | `harborrag` | Required `iss` claim. |
| `HARBORRAG_AUTH_AUDIENCE` | `harborrag-api` | Required `aud` claim. |
| `HARBORRAG_AUTH_MAX_TOKEN_LIFETIME_SECONDS` | `3600` | Maximum accepted difference between `iat` and `exp`. |
| `HARBORRAG_AUTH_CLOCK_SKEW_SECONDS` | `30` | Permitted verification clock skew. |

Do not commit the HMAC secret or use it as a tenant identifier. Production also needs the
other settings in [Engine and ingestion runtime configuration](config-file-reference.md).
`HARBORRAG_AUTH_MODE=none` is development-only: every request is an `owner` in every
tenant. Production refuses to start with it. With authentication off, the API serves
loopback connections only, unless you set `HARBORRAG_ALLOW_INSECURE_DEV=true`; that flag
acknowledges an unauthenticated listener and is not an authentication mechanism.

A token must carry claims like these:

```json
{"sub": "service-release-bot", "oid": "user-42", "role": "editor", "tenants": ["tenant-1"],
 "iat": 1787558400, "exp": 1787562000, "iss": "harborrag", "aud": "harborrag-api"}
```

- With `HARBORRAG_AUTH_USER_ID_CLAIM=oid`, the request belongs to `user-42` and `sub`
  stays the credential actor. Issue a stable signed `oid` for each person behind a shared
  service credential. With the default, `sub` is both. A missing or invalid user claim
  returns `401`; the request body cannot override it.
- `tenants` is a non-empty list of non-empty strings, matched exactly and case-sensitively.
  `"*"` grants every tenant; a high role without a matching grant is still rejected.

Roles rank `reader < editor < admin < owner`: a `reader` uses chat and read-only routes,
an `editor` adds connections and ingestion, an `admin` adds administrative routes such as
creating projects, and the MCP configuration editor and management API require `owner`.

Missing, expired, malformed or wrongly signed credentials return `401`. An insufficient
role or an ungranted tenant returns `403`. An ingestion run outside the principal's
tenants returns `404`, hiding whether it exists. A malformed `X-Tenant-Id` returns `422`,
also for a credential that holds `"*"`: a tenant ID is 1 to 128 letters, digits, `.`, `_` or
`-`, beginning with a letter or digit.

### MCP tools

MCP tools take the tenant in a top-level `tenant_id` argument; it cannot appear inside
`filters`:

```python
args = {"query": "deployment requirements", "tenant_id": "tenant-1", "top_k": 5}
result = await server.call_tool("vector_search", args, principal_id="user-1")
```

Authenticated transports accept a `reader` or `owner` token and check the tenant against
its grant; a key bound to one tenant acts only there. Local stdio without a token needs an
explicit `tenant_id`. A direct `McpServer.call_tool(...)` is a trusted in-process call:
`principal_id` labels audit records but does not authenticate, so an embedding
application must authorize callers itself.

Tenant entries in `config/mcp/server.yaml` merge over the global tool policy. They can
lower limits or disable a tool, but cannot raise a compiled safety ceiling, default
`tenant_id` or any other required argument, create tenants or move data. Unknown tenants
use the global policy. See
[Tenant overrides](../detailed-guides/mcp-server/tool-configuration.md#tenant-overrides)
and [Validation](../detailed-guides/mcp-server/tool-configuration.md#validation).

## Read access inside a tenant

Being in a tenant does not let a principal read every document in it. Retrieval, chat and
the MCP tools use one of two corpus access modes:

- `source_acl` (the code default): a principal reads a document only when current, trusted
  permission snapshots allow it for both the document's source and the document. Missing
  or expired snapshots deny access. Connectors do not synchronize these snapshots, and no
  command, route or tool imports them, so a tenant on `source_acl` reads nothing.
- `tenant_shared`: every principal in a shared tenant reads all of that tenant's
  published documents. Set `HARBORRAG_CORPUS_ACCESS_MODE=tenant_shared` and name the
  tenant in `HARBORRAG_CORPUS_SHARED_TENANT_ID`; every other tenant stays on
  `source_acl`, even in the same process. Set `HARBORRAG_CORPUS_SHARED_TENANT_ID=*`
  instead to share every tenant: a request then reads the whole corpus of the tenant it
  names. `*` widens what a caller reads inside a tenant, not which tenants it may name;
  that is still decided by its credential, so a reader key bound to one tenant reads
  only that tenant.

The shipped `env-example/.env.api.example` and `env-example/.env.mcp.example` set
`tenant_shared` for every tenant (`*`), and `env-example/.env.temporal.example` sets it
for the worker's own tenant, `DEFAULT`. Without those two lines every tenant is on
`source_acl`.

| Reader | Reads the two variables from |
| --- | --- |
| API and workers | Their own environment |
| CLI in a checkout | `env/.env.api`; see [Ask a grounded question](../cli-reference/README.md#ask-a-grounded-question) |
| MCP server | `env/.env.mcp`; see [Tenant-bound reader keys and shared corpus access](../detailed-guides/mcp-server/server-operations.md#tenant-bound-reader-keys-and-shared-corpus-access) |
| SDK | The application sets `AccessContext.corpus_mode` per request |

## One tenant namespace in every store

Every store names a tenant `{storage_namespace_prefix}_{tenant_id}`, such as
`harborrag_DEFAULT` for Qdrant collections, the FalkorDB graph and object-store keys;
Postgres rows carry `tenant_id`. `HARBORRAG_STORAGE_NAMESPACE_PREFIX` (default
`harborrag`) sets the prefix for all stores at once. Deployments that share the same
stores need distinct prefixes. Changing the prefix points the runtime at different
physical names; it does not rename or move existing data. Store-by-store details are in
[Tenant Isolation](../../developers/architecture/tenant-isolation.md#store-namespaces).

## Tenant lifecycle

There is no tenant lifecycle service or `tenant create` command; these are operator tasks.

### Onboard a tenant

1. Allocate one canonical ID; record its display name, environment, owners and retention
   policy outside HarborRAG. Grant only the required principals and roles.
2. Create its projects and connections with `harborrag projects create --tenant` and
   `harborrag connections create --tenant`, or the API. Parser, model and backend
   settings are shared by the process.
3. Add tenant-specific MCP policy to `config/mcp/server.yaml`, if needed, and make it the
   shared tenant (see [Read access inside a tenant](#read-access-inside-a-tenant)).
4. Start a tenant-scoped ingestion and keep its run ID; Qdrant collections are created on
   demand.
5. Before production traffic, compare the tenant's document and chunk counts with direct,
   tenant-named queries (SQL on the control database, the Qdrant collections API, a
   Cypher count in the tenant's graph), run a tenant-scoped chat question, and run a
   negative retrieval and authorization test against another tenant.

### Rename a tenant

A tenant ID is a storage namespace, not a display label: if only the display name changes,
keep the ID. There is no atomic rename across SQL, Qdrant, FalkorDB, object storage,
Temporal workflow histories, chat memory, caches, token grants and MCP configuration:

1. Stop or drain writes for the old ID, back up every authoritative store, and record the
   tenant's document, vector and graph counts.
2. Grant a restricted migration principal temporary access to both IDs, and create the new
   control-plane records and policy entries.
3. Reingest from the authoritative sources, or run a reviewed migration that rewrites every
   tenant-owned record and namespace.
4. Compare document, chunk, object, vector, graph and chat counts, and run positive and
   negative retrieval tests for both IDs.
5. Switch clients and token grants to the new ID. Keep the old namespace for the rollback
   window, then retire it only through reviewed, tenant-scoped deletion.

Changing `HARBORRAG_TENANT_ID` or the storage namespace prefix is not a migration.

### Delete or retire a tenant

There is no one-call cascade. Revoke access first, stop new work, back up according to
policy, and confirm the exact target before any deletion. The plan must cover:

- control-plane projects, connections, schedules, providers, members, activity, jobs,
  settings, ingestion runs, conversation memory, documents, document versions, source
  scopes and run events;
- the tenant's Qdrant collections, FalkorDB graph, and filesystem or S3 objects below its
  namespace prefix;
- model-cache, budget, rate-limit and singleflight state, where configured;
- Temporal Schedules, workflow histories and external backups, under their own
  retention policies;
- identity-provider grants, API tokens, MCP keys and MCP tenant overrides.

Deleting projections does not necessarily delete authoritative SQL or object-store data;
deleting authoritative data does not guarantee every rebuildable projection is gone.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Retrieval returns no results after a successful ingestion | Compare tenant IDs, then confirm the tenant is the configured shared tenant; `source_acl` without permission snapshots denies every document. See [Read access inside a tenant](#read-access-inside-a-tenant). |
| A command reads data under `DEFAULT`, or changing `HARBORRAG_TENANT_ID` hides old data | Pass `--tenant` explicitly; the setting changes the future fallback only. `HARBORRAG_TENANT_ID` changes the default of every CLI command, and of a `*` API credential that sends no `X-Tenant-Id`. |
| `harborrag ingestions start --tenant` fails with `422 reference_not_found` | The project or connection is not in that tenant. Create it there with `harborrag connections create --tenant` or the API. |
| The CLI stops with `has no data yet; pass --yes to create it` | Check `--tenant`, `HARBORRAG_TENANT_ID` and the profile for a typo; pass `--yes` only when you mean to create the tenant. |
| The CLI refuses a checkout | A directory found by walking up must be owned by you and not world-writable. Fix its ownership or permissions. |
| API returns `400 tenant_required` | The credential holds several tenants; send `X-Tenant-Id`. |
| API returns `401` | Check the token is present, signed with the configured secret, unexpired, within the maximum lifetime, and has the configured issuer, audience and user claim. |
| API returns `403` | Confirm the role is sufficient and `tenants` contains the exact tenant, or a deliberate `*`. |
| API returns `404` for a known ingestion run | The run is outside the principal's tenants; check the run's tenant and the token grant. |
| API returns `422` for a tenant | The ID is longer than 128 characters. Use an ID matching `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`. |
| API refuses to start with `auth_mode=none` or `auth_mode=oidc` | Production forbids disabled authentication, and OIDC is not implemented; use `hmac`. A non-loopback development listener needs `HARBORRAG_ALLOW_INSECURE_DEV=true`. |
| MCP returns `owner role required` | A `reader` key can run tools but not change server configuration; use the owner token. |
| MCP denies the requested tenant, or rejects a tenant default | The key or token must be granted that exact tenant. `tenant_id` and other required arguments cannot have defaults. |
| Chat session lookup returns `404` | The tenant, user and session ID must all match the session's owner. The user is the token's user claim, or an API key's owner. |
| A `.harbor` directory or a workspace name has no effect | Workspace profiles do not exist. The CLI reads its checkout's configuration; the SDK and services read the paths and environment they are given. |

Store-level symptoms (Qdrant names, namespace prefix, graph, raw object keys, model cache)
are in [Tenant Isolation](../../developers/architecture/tenant-isolation.md#troubleshooting).
See also [Connector configuration](connector-config.md), [Chat](../chat/README.md) and
[Deployment](../../developers/deployment/README.md).

## Load the SDK configuration from Python

`HarborRAG.from_config` loads only the file your application passes; it does not search
for one. Every key under `runtime:` must be a `RuntimeSettings` field, such as
`tenant_id`; any other key stops the load with
`Unknown HarborRAG runtime configuration fields:`. Keep secrets in the environment or a secret manager.

```python
from harborrag_runtime.sdk import HarborRAG

harbor = HarborRAG.from_config("sdk.yaml")  # runtime: {tenant_id: tenant-1, ...}
```
