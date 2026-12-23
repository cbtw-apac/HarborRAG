# Tenant Isolation

This page is for operators and contributors who need to know how HarborRAG keeps tenants
apart. It covers how the tenant travels from the application boundary to each store, how
each store separates tenants, how to verify isolation and what to check before running one
deployment for several tenants. Choosing a tenant ID, passing it from each surface, API
authentication and read access are user tasks, covered in
[Tenant and Workspace Status](../../users/configuration/workspace-mode.md). The graph's
tenant spine is in [Projection Rebuild](projection-rebuild.md#the-tenant-spine).

## Three independent controls

| Control | Question answered | HarborRAG mechanism |
| --- | --- | --- |
| Authentication | Who is calling? | API or MCP token verification, or a trusted embedding boundary. |
| Authorization | May this principal use this tenant and operation? | Tenant grants plus the API role or the MCP token role. |
| Data isolation | Which records and physical resources can the operation reach? | `AccessContext`, `StorageOperationContext`, tenant filters, namespaced keys and per-tenant collections and graphs. |

Passing one control does not replace the others. A valid token with no tenant grant is
denied. A permitted tenant without a sufficient role is denied. A correctly authorized
request must still use tenant-scoped repository operations.

## Implemented and not provided

| Capability | Status |
| --- | --- |
| Explicit tenant scope in the CLI, SDK, HTTP API and MCP tools | Implemented |
| `AccessContext` carrying principal and tenant through runtime and repository operations | Implemented |
| API roles and tenant grants; development mode can run without authentication | Implemented |
| Tenant-specific MCP tool policy in `config/mcp/server.yaml` | Implemented |
| Separate Qdrant collections and FalkorDB graph per tenant | Implemented |
| Tenant in object keys and in ingestion documents, versions, sources and runs | Implemented |
| Tenant-owned projects, connections, members, activity, jobs and settings | Implemented |
| Read access inside a tenant (`source_acl` or `tenant_shared`) | Implemented |
| [Per-tenant chat models](../../users/chat/models.md#per-tenant-models), opt-in with `HARBORRAG_CHAT_TENANT_CATALOGS_ENABLED` | Implemented |
| OIDC/JWKS authentication (`oidc` is reserved; the API fails closed if it is selected) | Not provided |
| Workspace profiles, such as a `.harbor` or `.harborrag` directory searched from the current directory, or `harborrag workspace use engineering` | Not provided |
| Automatic merging of user, repository, environment and tenant configuration files | Not provided |
| Per-tenant parser, embedding or rerank catalogs, process environment variables or secret-manager sessions | Not provided |
| Automatic databases, buckets, Redis databases or Temporal namespaces per tenant; one runtime stack per tenant | Not provided |
| Tenant registry, provisioning, invitation flow, suspension, retention workflow, atomic rename or cascading deletion | Not provided |
| Automatic synchronization of source-system permissions into permission snapshots | Not provided |

Connections, with their stored credentials, are per tenant, and chat models can be. The
parser, embedding and rerank catalogs and process credentials are shared unless the
embedding application composes separate runtimes. Stronger isolation comes from running
separate process stacks, credentials, databases, buckets, graphs and Temporal namespaces
per tenant or group of tenants. That is deployment composition done by the host platform;
the tenant ID alone does not create it.

## How tenant context propagates

There is one decision point at the application boundary and no later tenant re-selection:

```text
verified principal + requested tenant
                |
                v
          AccessContext
           /         \
          v           v
StorageOperationContext   ModelRequestMetadata
          |                    |
          v                    v
SQL / Qdrant / graph /    cache / budget /
object / state stores     telemetry metadata
```

### `AccessContext`

| Field | Contract |
| --- | --- |
| `principal_id` | Required, non-empty caller identity, up to 255 characters. |
| `tenant_id` | Required `TenantId`, used as the operational data boundary. |
| `corpus_mode` | `source_acl` (default) or `tenant_shared`; see [Read access inside a tenant](../../users/configuration/workspace-mode.md#read-access-inside-a-tenant). |

Create one after authentication and tenant authorization, and pass the same context
through SDK ingestion, vector retrieval and graph retrieval. Do not rebuild it from
document metadata, a connector payload or model output. `AccessContext` enforces scope; it
does not authenticate.

### `StorageOperationContext`

Repository methods receive a `StorageOperationContext`, which keeps the `AccessContext`
and adds durable operation metadata:

| Field | Purpose |
| --- | --- |
| `access` | Authenticated or trusted principal and the enforced tenant. |
| `operation_kind` | Bounded operation label, such as `vector.search`; defaults to `unspecified`. |
| `idempotency_key` | Optional replay and deduplication identity of a durable operation. |
| `document_id` | Optional document correlation identity. |
| `document_version_id` | Optional immutable-version correlation identity. |

```python
from harborrag_core.storage import StorageOperationContext

storage_context = StorageOperationContext.for_access(
    access,
    operation_kind="vector.search",
    idempotency_key="request-123",
)
```

`StorageOperationContext.for_access(...)` keeps the end-user principal.
`StorageOperationContext.system("tenant-1", ...)` assigns the fixed `harborrag-runtime`
principal for trusted background work; do not use it for an end-user request, because it
replaces the authenticated principal. `StorageOperationContext.tenant_id` exposes the
enforced tenant to repository implementations. Repository records that already contain a
tenant must match `context.tenant_id`; adapters reject a mismatch rather than silently
rewriting record ownership.

### Model request metadata

`ModelRequestMetadata` carries correlation fields such as `request_id`, `trace_id`,
`tenant_id`, `user_id`, `workflow_id`, collection and pipeline stage. It is separate from
`AccessContext` on purpose: model provider metadata is not an authorization object. When
you call model adapters directly, copy the authorized tenant explicitly:

```python
from harborrag_core.models import ModelRequestMetadata

model_metadata = ModelRequestMetadata(
    request_id="request-123",
    trace_id="trace-123",
    tenant_id=str(access.tenant_id),
    user_id=access.principal_id,
)
```

Do not derive tenant authorization from model metadata on the return path. Provider
headers and telemetry may carry a sanitized or hashed tenant identifier, but the original
`AccessContext` stays the data-access authority.

## How data isolation works

| Layer | Isolation behavior |
| --- | --- |
| Control-plane repositories | Tenant-owned records carry `tenant_id`; repository contracts expose tenant-scope filters. |
| Ingestion control plane | Documents, document versions, source scopes, runs and run events store the tenant and use it in reads and ownership checks. |
| Qdrant | Each tenant has physically separate collections. `tenant_id` is deliberately not a payload filter. |
| FalkorDB | Each tenant has a physically separate graph. `tenant_id` also takes part in node identity, uniqueness constraints, writes and retrieval filters. |
| Filesystem and S3 object stores | Logical object keys sit below the tenant's namespace prefix, `{storage_namespace_prefix}_{tenant_id}/`. |
| Temporal ingestion | The tenant is stored in workflow and source inputs, so retries and resumed activities keep the original scope. |
| Chat memory | Sessions and turns are keyed by tenant, user and session ID. The principal that acted is kept for audit only. |
| Model cache, singleflight and budgets | Model request metadata supplies `tenant_id`; configured policies can require it and partition state by tenant. |
| MCP tool policy | The tenant selects effective enablement, defaults and limits after transport authorization; the runtime context still provides data isolation. |

### Store namespaces

Every store names a tenant the same way, so finding or removing everything a tenant owns
takes one name per store:

```text
{storage_namespace_prefix}_{tenant_id}          # e.g. harborrag_DEFAULT
```

| Store | Physical name |
| --- | --- |
| Qdrant | `harborrag_DEFAULT_{logical_index}` (one collection per logical index, e.g. `_evidence`) |
| FalkorDB | graph `harborrag_DEFAULT` |
| S3 / MinIO, filesystem | key prefix `harborrag_DEFAULT/{logical_key}` in each bucket |
| Postgres | rows with `tenant_id = 'DEFAULT'` |

`HARBORRAG_STORAGE_NAMESPACE_PREFIX` (default `harborrag`) sets the prefix for all of
them. The tenant must be 1 to 128 ASCII letters, digits, `.`, `_` or `-`, beginning with a
letter or digit, and the prefix 1 to 64 letters, digits, `_` or `-`, beginning with a
letter. The namespace is derived from the trusted operation context before any query or
key is built, never from user input. That is why `tenant_id` is absent from the Qdrant
payload and cannot be used as a user-supplied filter to jump between collections.

### Graph isolation

FalkorDB's physical partition and its in-graph tenant predicates are both required; one
does not replace the other. The graph adapter includes `tenant_id` in merge identities,
uniqueness constraints, traversal predicates, administrative counts, cleanup and
projection deletion. This matters even when a node key is deterministic: two tenants can
ingest identical content and produce the same document-version or chunk key.

Each Qdrant evidence point also stores `graph_chunk_node_key` and `graph_source_node_key`:
the chunk's node and its document's source entity in the tenant graph, so a vector hit
joins the graph without re-deriving a node key.

Graph queries must use repository methods that receive a `StorageOperationContext`. Do not
run application-supplied Cypher directly against a graph, because that bypasses the
tenant predicates.

### Object-store isolation

Filesystem and S3 adapters map a logical object key to
`{storage_namespace_prefix}_{tenant_id}/{logical_key}`. Listing, reading, writing,
presigning and deletion compute the prefix from `context.tenant_id`. This is namespacing,
not encryption: bucket policy and infrastructure credentials must still prevent direct
access that bypasses HarborRAG.

### Relational isolation

Control-plane and ingestion records store `tenant_id` in indexed columns, composite
identities or explicit scope filters, and every tenant column accepts the full
128-character tenant ID. The process normally shares one set of database credentials, so
row-level tenant columns are an application-enforced boundary, not a separate database
account or schema per tenant. Operators who need physical database isolation must compose
separate deployments or adapters.

### Model-policy isolation

Put the tenant into `ModelRequestMetadata.tenant_id` when you use model adapters directly;
see [Model configuration](../../users/configuration/model-config.md). A tenant-isolated
policy may bypass or reject a request without it:

- response caching bypasses the cache when `require_tenant_id` is true and the metadata
  has no tenant;
- budget policy rejects the request when its tenant is required but missing;
- singleflight uses the response-cache key, so enabled singleflight inherits the cache's
  tenant partition;
- sensitive chat requests stay uncacheable unless sensitive caching is explicitly enabled,
  whatever the tenant scope.

## Security guidance

- Authenticate first, authorize the requested tenant, and only then build the
  `AccessContext`.
- Keep the tenant in a dedicated top-level field; never accept it from metadata or
  retrieval filters.
- Use the same tenant for ingestion and retrieval.
- Restrict wildcard grants and trusted system contexts to internal operations.
- Resolve source-system groups, inherited denies and other access rules before you import
  effective permission decisions. Connector credentials may read more than the serving
  principal may. The runtime's import function is `import_permissions` in
  `harborrag_runtime/topology/security_operations.py`; no command, route or tool exposes
  it.
- Never concatenate an unvalidated tenant into SQL, Cypher, a filesystem path or a
  provider query; use the typed contracts and repository adapters.
- Treat direct backend access as privileged administration, because it can bypass the
  application's tenant checks.
- Keep model request metadata free of credentials and sensitive content; `tenant_id` is
  correlation and partitioning metadata, not an authorization token.

## Verify isolation in both directions

Test both positive and negative behavior, not only that tenant A can read its own data:

| Test | Tenant A expectation | Tenant B expectation |
| --- | --- | --- |
| Ingest sentinel document A | Run succeeds and records tenant A | No ownership or projection records appear |
| Retrieve a unique phrase from A | Phrase is returned | Phrase is absent |
| Ingest sentinel document B | A's counts do not change | Run succeeds and records tenant B |
| Retrieve a unique phrase from B | Phrase is absent | Phrase is returned |
| Use an A-only API token with a tenant B request | `403` | Not applicable |
| Read a B run ID with an A-only token | `404`, hiding that the run exists | The run is visible to an authorized B reader |
| Call an MCP tool for B with an A-only token | Authorization fails | A token granted B can call it |
| Inspect Qdrant | A and B have distinct physical collections | Neither collection holds the other's points |
| Inspect FalkorDB | All returned nodes and relations have tenant A | All returned nodes and relations have tenant B |
| List object artifacts through HarborRAG | Only A's logical keys are visible | Only B's logical keys are visible |

Repeat these tests after schema migrations, projection rebuilds, tenant-policy changes,
authentication changes and restore exercises. Use unique synthetic sentinel text rather
than customer content, so a failed test is safe to inspect.

## Production readiness checklist

Before you treat one deployment as multi-tenant, confirm all of the following.

**Identity and authorization**

- `HARBORRAG_ENV=prod` and an implemented authenticated mode are set.
- A trusted identity service issues tokens; tenants cannot add themselves to the
  `tenants` claim.
- Roles follow least privilege, and wildcard tenant grants are exceptional.
- The application authorizes the tenant before it builds SDK or storage contexts.
- HMAC secrets, connector credentials, model keys, database credentials and object-store
  credentials come from protected deployment configuration.

**Configuration and runtime**

- Every automated CLI, API, SDK and MCP call supplies an explicit tenant.
- API replicas and workers use compatible connector, parser, model, storage and
  namespace-prefix settings.
- Durable workflow inputs keep the tenant across retry, resume and worker restart.
- Tenant-specific MCP settings are reviewed as policy, not mistaken for data provisioning.
- No component assumes that `EngineConfig.tenant` or the process fallback can override an
  explicit request context.

**Storage and network controls**

- PostgreSQL, Qdrant, FalkorDB, Redis, object storage and Temporal are not exposed to
  untrusted tenant clients.
- Service credentials have the minimum infrastructure permissions they need.
- Backups and restores keep the tenant and can restore a single tenant when policy
  requires it.
- Operators know which stores are authoritative and which are rebuildable projections
  before cleanup or disaster recovery.
- Direct database, Cypher, Qdrant and object-store administration names an explicit tenant
  and is reviewed independently.

**Observability and incident response**

- Tenant IDs are stable, non-secret and free of personal data, because they may appear in
  logs, metrics, traces, collection names and audit metadata.
- `request_id`, `trace_id`, workflow or run ID, principal and tenant are recorded as
  separate correlation dimensions.
- Alerts can name the affected tenant without logging document or model content.
- Incident procedures can revoke a tenant grant without rotating unrelated tenants, and can
  stop a tenant's new ingestion before cleanup.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Qdrant reports an invalid collection name | Check the tenant, logical index and namespace prefix for unsupported characters or excessive length. |
| Qdrant retrieval is empty after changing the namespace prefix | The new prefix selects different physical names; restore the prefix or rebuild the projections. |
| Graph results look incomplete | Check that vector retrieval and graph traversal used the same tenant, and that the active projection was published for that tenant. |
| Object keys are not where you expect in the raw bucket | HarborRAG stores them below the tenant's namespace prefix, such as `harborrag_DEFAULT/`; read them through the object-store adapter. |
| SDK data crosses a tenant boundary in an embedding application | Audit authentication and authorization before the `AccessContext` is built; the SDK trusts the context the host supplies. |
| A model cache is bypassed or a budget request is rejected | Fill `ModelRequestMetadata.tenant_id` when the configured policy requires tenant isolation. |
