# Installation

Choose how to install HarborRAG's Python packages, which extras to add, and which parser
backends to install. To get started, clone the repository and follow the
[Quick Start](quick-start.md): that is the path these docs describe. This page is the
reference behind it.

## Requirements

- Python 3.12. The repository pins it in `.python-version`, and uv downloads it when it is
  missing. The PyPI packages require Python 3.12 or newer.
- [uv](https://docs.astral.sh/uv/getting-started/installation/) for the repository workflow
  (Option A), or `pip` 25.1 or newer and `make` (Option B).
- [Docker Engine with Compose v2](https://docs.docker.com/get-started/get-docker/) for the
  local data and Temporal stacks.
- The native libraries an optional parser or provider needs.

## Install from a clone of the repository

```bash
git clone https://github.com/cbtw-apac/HarborRAG.git
cd HarborRAG
```

Then set up the environment one of two ways. They are alternatives, not successive steps:
running both installs the same packages twice, into different environments.

| | Option A: `uv` | Option B: `pip` and the Makefile |
| --- | --- | --- |
| Requires | [uv](https://docs.astral.sh/uv/) | `python -m venv` and `make` |
| Creates | `.venv/`, managed by uv | `.venv/`, which you activate yourself |
| Run commands with | `uv run <command>` | `<command>`, after activating |
| Use when | You follow the guides or contribute; the [Quick Start](quick-start.md), [Running HarborRAG from a checkout](../developers/checkout-quick-start.md) and CI use it | You need a plain editable install, or uv is unavailable |

Pick Option A unless something rules it out. Either option also gives you the `config/`
examples, the `scripts/deployment/dev.sh` service stack and the test suite, which the PyPI
packages do not ship.

### Option A: uv

```bash
uv sync --all-packages --extra production
```

This installs both packages, `harborrag` and `harborrag-mcp-server`, in editable mode, with
the clients the `harborrag` command needs to reach the local stack: Temporal, PostgreSQL,
Qdrant, FalkorDB and MinIO. uv also installs the `dev` and `docs` dependency groups, which
hold the lint, type-check, test and documentation tools. Without `--extra production`, the
stack clients are left out and `harborrag ingestions start` cannot reach Temporal.

Run tools through the managed environment, with no activation step:

```bash
uv run harborrag --help
uv run pytest
```

CI syncs with `uv sync --all-packages --all-extras`, which pulls every heavy and
provider-specific extra. Use it only when you need every PDF engine, repository SDK and
telemetry integration.

### Option B: editable pip install

Create and activate a virtual environment, then let the Makefile install both packages:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
make bootstrap
```

Commands run directly once the environment is active:

```bash
harborrag --help
pytest
```

`make bootstrap` runs this command:

```bash
python -m pip install -e ".[api,production]" -e packages/harborrag-mcp-server --group dev
```

It installs `harborrag` with the HTTP API and the production stack, Temporal client
included, the MCP server, and the `dev` group's lint, type-check and test tools. `--group`
reads the group from `pyproject.toml` and needs pip 25.1 or newer, which the
`pip install --upgrade pip` step provides.

See [Contributing](../../CONTRIBUTING.md) for the quality gates and the full development
setup.

## Install from PyPI

The PyPI packages are for using HarborRAG as a Python library, through the
[Python SDK](../users/python-sdk/README.md). The operator CLI, `harborrag`, runs from a
repository checkout, as in the [Quick Start](quick-start.md).

These instructions describe 2.0.0. If your installed version is 2.0.0a2, review the
[upgrade checklist](../users/upgrading/2.0.0.md) before changing versions.

HarborRAG ships two packages:

| Package | Contains |
| --- | --- |
| `harborrag` | the Python SDK, the runtime, conversation memory, the `harborrag` command and the HTTP API |
| `harborrag-mcp-server` | the MCP server, which requires `harborrag` at the same version |

For the SDK with the clients of the local stack, install the `local` extra:

```bash
pip install "harborrag[local]"
```

A bare `pip install harborrag` has none of the clients for the local stack: add an extra for
those. It does not include the MCP server; see [Install the MCP server](#install-the-mcp-server).

### Choose the extras you need

Each extra adds the third-party clients its providers require. 2.0.0 removes the `cli`,
`memory` and `mcp` extras of 2.0.0a2: every install has the command and conversation memory,
and the MCP server is its own package.

| Install | Adds | Use it when |
| --- | --- | --- |
| `harborrag` | the SDK, the runtime, conversation memory and the `harborrag` command | you supply the provider clients yourself |
| `harborrag[local]` | Qdrant, FalkorDB, PostgreSQL, S3 and Temporal clients, model client, chunking and code grammars, control plane, parsers, LiteParse PDF and tables | you use the SDK against the local stack |
| `harborrag[chat]` | model client | chat completion, embeddings and reranking |
| `harborrag[reader]` | Qdrant, FalkorDB, PostgreSQL and S3 clients, model client and control plane | you only read the stores, as the MCP server does |
| `harborrag[server]` | the HTTP API server and the `reader` clients | running the HTTP API |
| `harborrag[production]` | the `reader` clients, parsers, chunking and code grammars, LiteParse PDF, tables, Redis, Langfuse, OpenTelemetry and the Temporal client | a deployment's worker and CLI, which ingest |
| `harborrag[temporal]` | Temporal client | durable orchestration: `ingestions start`, `pause`, `resume`, `cancel` |
| `harborrag[qdrant]` | `qdrant-client` | Qdrant vector storage |
| `harborrag[falkordb]` | `falkordb` | FalkorDB graph storage |
| `harborrag[postgres]` | `asyncpg` plus the control plane | a PostgreSQL-backed control plane |
| `harborrag[s3]` | `aiobotocore` | S3 artifact storage |
| `harborrag[redis]` | `redis` | Redis-backed features |
| `harborrag[all]` | every extra above and every parser and PDF backend | you want the full surface; it does not include the MCP server |

Extras combine, so install exactly the set you need:

```bash
pip install "harborrag[qdrant,falkordb,chat]"
```

`harborrag[all]` is a superset of `harborrag[local]`.

### Chat and embeddings need a model client

Chat, embedding and reranking all go through the model client in the `chat` extra. Without
`harborrag[chat]`, or an extra that includes it such as `local`, `server` or `all`, those
calls fail on a missing import even though the rest of HarborRAG works.

### Install the MCP server

```bash
pip install "harborrag-mcp-server[reader]"
```

The `reader` extra installs `harborrag[reader]`, the clients the MCP tools read the stores
with. The `ui` extra adds the optional HarborRAG Explorer UI server, `harborrag-mcp-ui`.

### The layers inside `harborrag`

`harborrag` carries every layer of HarborRAG as its own import package: `harborrag_core`,
`harborrag_adapters`, `harborrag_engine`, `harborrag_memory`, `harborrag_runtime` and
`harborrag_app`, with `harborrag` as the public facade. 2.0.0a2 published each layer as a
separate package, such as `harborrag-core`; 2.0.0 does not, and the
[upgrade guide](../users/upgrading/2.0.0.md#two-packages-replace-eight) maps each one to its
replacement. Each layer's README is in the package reference section of the documentation.

## Run the installed commands

| Command | Provided by | Available with |
| --- | --- | --- |
| `harborrag` | `harborrag` | `harborrag`, with or without extras |
| `harborrag-mcp` | `harborrag-mcp-server` | `harborrag-mcp-server` |
| `harborrag-mcp-ui` | `harborrag-mcp-server` | `harborrag-mcp-server[ui]` |

A PyPI install puts these on your `PATH`. `harborrag --help` works anywhere, but the other
`harborrag` commands run only inside a repository checkout. Elsewhere they exit 1, and in a
terminal, or with `-o table`, they print
`harborrag: no project found. Run it inside a HarborRAG repository checkout, ...`; in a pipe
or a script they print the same message in a JSON error envelope.

In a repository checkout, `uv sync --all-packages` installs the console scripts into the
workspace environment, so prefix them with `uv run`:

```bash
uv run harborrag --help
uv run harborrag-mcp --help
```

If you synced without `--all-packages`, `harborrag-mcp` and `harborrag-mcp-ui` are missing
from the environment: select the package (`uv run --package harborrag-mcp-server harborrag-mcp --help`)
or re-sync with `--all-packages`.

## Add parser and PDF extras

`harborrag` keeps document parsing optional. Install only the families your content needs:

```bash
pip install "harborrag[parsers]"        # text, Office and image formats, PyMuPDF, LiteParse
pip install "harborrag[pdf-docling]"    # Docling with RapidOCR
pip install "harborrag[pdf]"            # every supported PDF backend
pip install "harborrag[parsers-all]"    # parsers plus every PDF backend
```

Narrower extras exist for single backends: `pdf-pymupdf`, `pdf-liteparse`, `pdf-mineru`,
`pdf-ocr`, `document`, `spreadsheet`, `presentation`, `markup`, `image`, `image-tesseract`
and `image-rapidocr`.

In a checkout with Option B, use the editable form:

```bash
python -m pip install -e ".[parsers]"
```

Some PDF backends download models or need platform-specific runtimes. The `pdf` extra
includes RapidOCR and the CPU `onnxruntime` package; Docling can independently use CUDA, MPS
or XPU through an accelerator-enabled PyTorch installation.

## Verify the install

In a checkout:

```bash
uv run harborrag doctor
uv run python scripts/check_dependency_direction.py
```

`harborrag doctor` checks the checkout's catalogs and the local services, Temporal included.
Its service checks fail until the stack is running, so run it after
[starting the local stack](quick-start.md#3-start-the-local-stack). In a checkout, the
`connector credentials` check warns until `env/.env.connector` holds the remote
connections' credentials; a warning does not fail `doctor`.

After a PyPI install, check that the SDK imports:

```bash
python -c "import harborrag; print(harborrag.__all__)"
```

It prints the names the public facade exports, such as `HarborRAG` and `RetrievalRequest`.

## Fix common install issues

- `ModuleNotFoundError` for a provider client: install the extra that supplies it, for example
  `harborrag[qdrant]` or `harborrag[chat]`.
- `ModuleNotFoundError: harborrag_*` in a checkout: run commands through `uv run`, activate
  the expected virtual environment, or reinstall the editable packages.
- `harborrag ingestions start` or another stack command fails on a missing module such as
  `temporalio` in a checkout: sync with `--extra production` (Option A), or run
  `make bootstrap` again (Option B).
- Optional parser import error: install the `harborrag` extra the error names, plus any
  native or model prerequisites that backend documents.
- Model configuration fails with `environment variable <NAME> is not set`: every `${NAME}` in
  `config/models/models.yaml` is expanded when the file loads, so each one must be set. A set
  but blank value is refused too: a blank model name when the catalog loads, and a blank key
  when the model's client is built. `harborrag doctor` names each blank `${NAME}` reference,
  and `python -m harborrag_adapters.models validate` does too for the family it checks.
- uv uses an unwritable global cache in a restricted environment: set `UV_CACHE_DIR` to a
  writable project or temporary directory.

See [Troubleshooting](../users/troubleshooting/README.md) for runtime and quality-gate issues.
