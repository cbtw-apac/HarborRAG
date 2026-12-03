# harborrag-engine

The provider-neutral ingestion and retrieval engine of
[HarborRAG](https://github.com/cbtw-apac/HarborRAG): deterministic chunking, dense and
sparse representations, vector and graph projection batches, authoritative retrieval, the
reader tool catalog and the chat prompts. It imports only `harborrag_core` and
`jsonschema`; providers, databases and Temporal are injected by the runtime.

To use HarborRAG as a library, import the `harborrag` facade instead. Import
`harborrag_engine` directly when you build your own composition on HarborRAG's engine
policies.

## Install

This layer ships inside the [`harborrag`](https://pypi.org/project/harborrag/) package and is
not published on its own. Installing `harborrag` makes `harborrag_engine` importable:

```bash
pip install harborrag
```

## What it provides

```text
harborrag_engine/
├── ingestion/
│   ├── admission.py         # source change and version planning
│   ├── base.py              # BaseDocumentNormalizer and BaseChunker
│   ├── tables.py            # flat table artifact builder
│   ├── title_content.py     # title fallback for documents whose body normalizes to nothing
│   ├── recovery.py          # workflow inputs rebuilt from durable task requests
│   ├── normalizer.py        # canonical normalization between parser output and ingestion
│   ├── normalizers/         # source-aware normalizer routing and builder
│   ├── chunking/            # deterministic route and evidence chunking
│   ├── representations/     # dense and sparse representation policy
│   ├── projections/         # vector and graph projection batches and their verification
│   ├── release/             # document release stages, pipeline, service, lifecycle, materialization and projection
│   ├── source/              # source ingestion request models and task records
│   ├── maintenance/         # cleanup, reindex planning and the reindex service over core ports
│   ├── operations.py        # ingestion runs as the API's `Ingestion` object
│   ├── presenters.py        # public projections, request hashing and cursors
│   ├── failure_inbox.py     # failed documents of a tenant and their retry
│   └── models.py            # transport-neutral ingestion commands and cursors
├── retrieval/               # authoritative retrieval, fusion, evidence and the rerank port
│   └── service/             # RuntimeRetrievalService, its contracts, reader services and PassageReranker
├── topology/                # evidence validation and deterministic semantic projection policies
├── tools/                   # reader tool catalog, schemas, handlers and checked invocation
├── control_plane/           # connections, projects and runs in the HTTP API's shapes
├── security/                # rules for MCP reader keys
├── chat/
│   ├── prompts/             # typed, packaged, provider-neutral chat prompts
│   └── scope.py             # the projects and connections a chat turn reads
├── testing/                 # in-memory retrieval fakes shared by engine and runtime tests
├── config.py                # EngineConfig: tenant and environment
└── policy.py                # EnginePolicy: concurrency and retrieval top-k limits
```

These boundaries hold across the package:

- Core domain records and ports stay provider-neutral. Connectors, parsers, models and
  repositories come in through adapters.
- Provider writes and Temporal orchestration stay outside the engine.
- `RetrievalPipeline` has an optional `ResultReranker` stage but holds no rerank model.
  `PassageReranker`, in `harborrag_engine.retrieval.service.reranking`, orders passages
  through a rerank client that the runtime builds and passes in.
- Chat prompt definitions are provider- and transport-neutral; the runtime binds the
  model clients.
- Reader tools bind only to core reader ports. The MCP server invokes them through one
  policy, validation and output-budget boundary.
- Conversation identity and memory contracts live in core; their PostgreSQL persistence
  lives in adapters, outside chat orchestration.

## Chunk a canonical document

`harborrag_engine.ingestion.chunking` turns one normalized document into canonical
route and evidence chunks before they reach the immutable chunk registry. Build the
service with `build_chunking_service`, passing a `ChunkingConfig`, a model-compatible
`TokenCounter` and a `TextRefiner`. `ChunkingService.chunk` is synchronous, pure and
deterministic. It returns a `ChunkingResult` holding canonical core `ChunkRecord` values,
each with a stable `logical_chunk_id` and a content-specific `chunk_id`, plus a manifest
of lightweight chunk references. The runtime persists that validated set through its
immutable artifact repositories.

`ChunkingConfig` maps a normalized connector name to a chunking profile; it never routes
on raw media types, because Markdown, HTML, JSON, PDF and Office structure is resolved
earlier by parser and normalizer adapters. Confluence and Jira have maintained source
strategies; every other connector uses the canonical fallback or adds its own
`ChunkStrategy` through `additional_strategies`. A `TextRefiner` is required because the
profile's `maximum_tokens` is a hard limit the result must meet.

The profile limits are described in
[Chunking configuration](https://github.com/cbtw-apac/HarborRAG/blob/main/docs/users/configuration/chunking-config.md).
The stages, the package map and how to add a source strategy are in the
[chunking package notes](https://github.com/cbtw-apac/HarborRAG/blob/main/packages/harborrag-engine/src/harborrag_engine/ingestion/chunking/README.md).

## Build representations and projections

`harborrag_engine.ingestion.representations` creates versioned dense and sparse
representations. `harborrag_engine.ingestion.projections` maps validated chunks and
canonical relations into deterministic staged vector and graph batches:

```text
validated chunks + representation manifest + canonical relations
  -> Qdrant route/evidence batches
  -> FalkorDB document/section/table/comment batches
  -> cross-projection verification
  -> Postgres-controlled publication in the runtime
```

Projection builders are pure and provider-independent. They never publish a version,
call Qdrant or FalkorDB, or treat a projection store as authoritative. The runtime owns
staged writes, verification and the Postgres activation transaction; provider adapters
own native payload and query translation.

## Contributing

See [CONTRIBUTING](https://github.com/cbtw-apac/HarborRAG/blob/main/CONTRIBUTING.md).
Tests for this package live in `packages/harborrag-engine/tests/`. Run them from the
repository root:

```bash
uv run pytest packages/harborrag-engine/tests
```

The retrieval tests, which need only core and engine, live in
`packages/harborrag-engine/tests/retrieval/`. They share the in-memory fakes of
`harborrag_engine.testing.retrieval_fakes` (embedding client, vector repository, chunk
reader, graph repository, topology repository and a `resources()` builder), which import
no test framework, so the runtime tests use them too. A fake that needs the runtime or an
adapter stays in the suite that needs it.

The default run skips tests marked `integration`. Select them explicitly:

```bash
uv run pytest packages/harborrag-engine/tests -m integration
```

`tests/ingestion/smoke/run.py` is a fast, provider-independent liveness check of the
engine ingestion path; see its
[README](https://github.com/cbtw-apac/HarborRAG/blob/main/packages/harborrag-engine/tests/ingestion/smoke/README.md).
The deployed end-to-end ingestion smoke lives in `harborrag-runtime`, which owns provider
composition and Temporal orchestration.

## License

Apache License 2.0.
