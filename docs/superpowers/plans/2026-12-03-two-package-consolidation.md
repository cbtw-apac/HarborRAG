# Two-Package Consolidation and Stale-Code Removal Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Publish HarborRAG 2.0.0 as two PyPI distributions, `harborrag` and `harborrag-mcp-server`, instead of eight, and delete code that no product path uses.

**Architecture:** The seven layer directories under `packages/` stay where they are and keep their import names (`harborrag_core`, `harborrag_adapters`, `harborrag_engine`, `harborrag_memory`, `harborrag_runtime`, `harborrag_app`, `harborrag`). Their six-plus-one `pyproject.toml` files are deleted; the repository-root project is renamed from `harborrag-workspace` to `harborrag` and builds one wheel from those directories with hatchling. `packages/harborrag-mcp-server` remains the only uv workspace member and depends on `harborrag` at the exact same version. Layer boundaries continue to be enforced by `.importlinter`, not by distribution boundaries.

**Tech Stack:** Python 3.12, uv workspaces, hatchling, import-linter, pytest (xdist), mypy, ruff, GitHub Actions, Docker.

**Spec:** `/home/huynguyentu/Workspace/harborrag-main-branch/reports/HarborRAG package design review.md` (target structure, section "Target: two Python names") and the stale-module audit delivered earlier in the same conversation (lists reproduced in Tasks 1 and 2).

## Global Constraints

- Version stays `2.0.0` everywhere. No import path that survives may be renamed.
- No source file moves between directories. Only deletions, plus edits to configuration, tooling and documentation.
- `harborrag-mcp-server` pins `harborrag==2.0.0` exactly; nothing else carries a first-party pin.
- The base dependency set of `harborrag` must equal today's resolved third-party closure of bare `pip install harborrag`, minus `langchain-core` and what only it brings.
- Alembic revisions and the ORM table definitions (`MemoryRow`, `ConversationMemoryLegacyRow`) are not touched: dropping the `memories` and `conversation_memory_legacy` tables belongs to the separate baseline-squash work.
- `MemoryAdministrationService.erase_user` keeps erasing sessions, messages and completion requests. It is the documented erasure path for 2.0.0.
- Every task ends with `uv run lint-imports`, `uv run ruff check .`, `uv run mypy` and the named pytest selection passing.
- Out of scope, each needing its own decision: retiring names already on PyPI (shim releases), the topology operator services and `ingestion/maintenance/projection_admin.py`, the model secret resolvers under `harborrag_adapters/models/runtime/secrets/`, test scaffolding that lives in `src` (`parsers/compat.py`, the 18 `parsers/**/config.py`, `repositories/backends/{redis,sqlite}.py`), and the agent-integration kit (images, remote MCP, skills).

## Review Focus

- A fresh virtualenv installing only the built `harborrag` wheel imports every name in `harborrag.__all__` and runs `harborrag --version`: Task 3, wheel smoke test.
- A fresh virtualenv installing `harborrag-mcp-server` plus the local `harborrag` wheel finds `defaults/mcp.yaml` and `server/static/status.html` as package data: Task 3, wheel smoke test.
- An environment variable such as `HARBORRAG_MEMORY_ENABLED=true` left in an operator's env file must not fail startup after the settings are removed: Task 1, settings test.
- A chat turn in a session still replays exactly the last three completed exchanges and a one-off question replays none: Task 1, existing `test_recent_memory_context.py` kept green.
- `erase_user` on a store that has sessions but no long-term memory repository completes and reports zero memories: Task 1, erasure test.

---

### Task 1: Remove the long-term memory pipeline

**Files:**
- Delete in `packages/harborrag-memory/src/harborrag_memory/`: `manager.py`, `config.py`, `errors.py`, `identity.py`, `schemas.py`, `tiers/short_term.py`, `tiers/long_term.py`, `langchain/` (whole folder), and everything in `context/` except `result.py` and `__init__.py`.
- Delete in `packages/harborrag-runtime/src/harborrag_runtime/`: `memory/{facade,context_service,embedder,entities,index,model,policy,service,composition}.py`, `config/memory_settings.py`, `testing/memory_fakes.py`.
- Delete in `packages/harborrag-adapters/src/harborrag_adapters/`: `models/chat/langchain/` (whole folder), `repositories/vector/memory_index.py`, `repositories/vector/memory_index_mapping.py`, `repositories/database/control_plane/memory.py`, `repositories/memory/` (empty package).
- Delete: `packages/harborrag-engine/src/harborrag_engine/chat/memory_block.py`.
- Modify: `harborrag_memory/__init__.py`, `harborrag_memory/context/__init__.py`, `harborrag_memory/context/result.py`, `harborrag_memory/tiers/__init__.py`, `harborrag_memory/administration.py`, `harborrag_memory/erasure.py`, `harborrag_memory/presenters.py`, `harborrag_runtime/memory/__init__.py`, `harborrag_runtime/sdk/runtime.py`, `harborrag_runtime/contracts.py`, `harborrag_runtime/config/settings.py`, `harborrag_runtime/composition/control_plane.py`, `harborrag_runtime/application/composition/service.py`, `harborrag_runtime/application/memory/{__init__,composition,client,context}.py`, `harborrag_runtime/application/chat/prompting.py`, `harborrag_runtime/testing/chat_fakes.py`, `harborrag_adapters/repositories/vector/__init__.py`, `harborrag_core/ports/memory.py`.
- Delete tests: the 24 files in `packages/harborrag-memory/tests/` other than `test_conversation_directory.py`, `test_conversation_exchange.py`, `test_conversation_turn_locks.py`, `test_in_memory_conversation_coordination.py`, `conftest.py`; in `packages/harborrag-runtime/tests/unit/`: `test_memory_anchored_recall.py`, `test_memory_embedder.py`, `test_memory_entities.py`, `test_memory_index_wiring.py`, `test_memory_project_scope_setting.py`, `test_memory_retention_policy.py`, `test_memory_runtime.py`, `test_conversation_memory.py`, `test_conversation_memory_history_contract.py`; in `packages/harborrag-adapters/tests/`: `models/unit/chat/{langchain_model_support,test_langchain_model,test_langchain_model_tools,test_langchain_message_conversion}.py`, `repositories/unit/test_vector_qdrant_memory/`, `repositories/integration/test_memory_repository*.py`.
- Test: `packages/harborrag-runtime/tests/application/memory/test_recent_memory_context.py`, `packages/harborrag-runtime/tests/application/control_plane/test_review_user_erasure.py`, new `packages/harborrag-runtime/tests/unit/test_removed_memory_settings.py`.

**Interfaces:**
- Produces: `harborrag_memory.context.result.MemoryContext` as a frozen dataclass with exactly `messages: tuple[ConversationMessage, ...]` and `standalone_query: str`.
- Produces: `MemoryAdministrationService(conversations, pending_effects=None)` with public methods `erase_session`, `erase_user`, `recover_erasure` only. `ErasureReport.as_dict()` keeps the keys `memories` and `index_points`, always `0`, so the documented report shape does not change.
- Produces: `harborrag_runtime.memory` exporting only the conversation contracts it re-exports from `harborrag_core.ports.conversation` and `harborrag_core.ports.usage`, plus `MemoryContext`. `HarborRAG` has no `memory` attribute.
- Produces: `harborrag_core.ports.memory` reduced to `MemoryOwner` and `MemoryScope`.

- [ ] **Step 1: Write the failing tests**

```python
# packages/harborrag-runtime/tests/unit/test_removed_memory_settings.py
import dataclasses

import pytest

from harborrag_memory.context.result import MemoryContext
from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.sdk import HarborRAG, HarborRAGConfig


def test_runtime_settings_has_no_memory_fields() -> None:
    assert not [name for name in RuntimeSettings.model_fields if name.startswith("memory_")]


def test_stale_memory_environment_does_not_fail_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARBORRAG_MEMORY_ENABLED", "true")
    monkeypatch.setenv("HARBORRAG_MEMORY_RETENTION_DAYS_USER", "365")
    RuntimeSettings()


def test_sdk_has_no_memory_facade() -> None:
    assert not hasattr(HarborRAG(HarborRAGConfig()), "memory")


def test_memory_context_carries_only_the_replay_window() -> None:
    assert [field.name for field in dataclasses.fields(MemoryContext)] == [
        "messages",
        "standalone_query",
    ]
```

Add to `test_review_user_erasure.py`:

```python
async def test_erase_user_without_long_term_store_reports_zero_memories() -> None:
    conversations = InMemoryConversationMemory()
    await conversations.create(ConversationIdentity("tenant-1", "user-1", "session-1", "user-1"))
    service = MemoryAdministrationService(conversations=conversations)
    report = await service.erase_user(
        MemoryOwner(tenant_id="tenant-1", user_id="user-1"), actor="admin"
    )
    assert report.as_dict()["sessions"] == 1
    assert report.as_dict()["memories"] == 0
    assert report.as_dict()["index_points"] == 0
```

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest packages/harborrag-runtime/tests/unit/test_removed_memory_settings.py packages/harborrag-runtime/tests/application/control_plane/test_review_user_erasure.py -n 0`
Expected: FAIL (memory fields exist, `HarborRAG.memory` exists, `MemoryContext` has six fields, constructor requires `memories`).

- [ ] **Step 3: Delete the files listed above and reduce the surviving modules to the Interfaces block**

`prompting.prompt_text(query: str) -> str` loses its `summary` and `memories` parameters. `ChatApplicationService` wiring in `application/composition/service.py` drops `long_term_memories` and `long_term_memory_index`. `ControlPlaneRepositories` loses the `memories` field. If the settings model forbids unknown environment variables, add the 19 removed `HARBORRAG_MEMORY_*` names to its ignored set so Step 1's second test passes.

- [ ] **Step 4: Remove `langchain-core` from `packages/harborrag-memory/pyproject.toml`, the `langchain` extra from `packages/harborrag-adapters/pyproject.toml`, and `langchain-core` from the root `dev` extra; run `uv lock`**

- [ ] **Step 5: Update tests that referenced removed names**

`packages/harborrag-app/tests/app_test_fixtures.py` and the chat tests under `packages/harborrag-runtime/tests/application/chat/` construct `MemoryAdministrationService` and `MemoryContext`; change the calls to the new signatures. `test_chat_service_anchoring.py` tests recall anchoring and is deleted.

- [ ] **Step 6: Run the gates**

Run: `uv run pytest packages/harborrag-memory/tests packages/harborrag-runtime/tests packages/harborrag-app/tests packages/harborrag-adapters/tests/repositories/unit packages/harborrag-adapters/tests/models && uv run lint-imports && uv run ruff check . && uv run mypy`
Expected: all pass; `grep -rn "langchain_core" packages/*/src` prints nothing.

- [ ] **Step 7: Update docs and commit**

Remove the "SDK memory settings" section and the `HarborRAG.memory` references from `docs/users/chat/memory.md`, the `HARBORRAG_MEMORY_*` block from `env-example/.env.api.example`, the optional memory model from `env-example/.env.models.example` and `docs/users/configuration/model-config.md`, and rewrite `packages/harborrag-memory/README.md` to describe the conversation layer only.

```bash
git add -A
git commit -m "refactor(memory): remove the unused long-term memory pipeline"
```

### Task 2: Delete modules with no production use

**Files:**
- Delete: `packages/harborrag-adapters/src/harborrag_adapters/repositories/policies/key_encoding.py`
- Delete: `packages/harborrag-core/src/harborrag_core/schemas/{documents,cache,state}.py`, `packages/harborrag-core/src/harborrag_core/models/cost.py`
- Delete: `packages/harborrag-engine/src/harborrag_engine/retrieval/evidence.py`
- Delete: `packages/harborrag-runtime/src/harborrag_runtime/temporal/{process_isolation,task_registry,submission}.py`, `packages/harborrag-runtime/src/harborrag_runtime/ingestion/stage_observation.py`
- Modify (remove one unreferenced symbol each): `LoggingStorageTelemetryHook` in `harborrag_adapters/repositories/telemetry.py`, `cited_results` in `harborrag_runtime/application/chat/presenters.py`, `github_raw_url` in `harborrag_adapters/connectors/github/repository_paths.py`, `TopologyPermissionRepositoryPort` in `harborrag_core/ports/topology.py`
- Delete tests: `packages/harborrag-core/tests/test_model_cost.py`, `packages/harborrag-runtime/tests/runtime_ingestion/unit/temporal/test_submission.py`, and the tests of `process_isolation`
- Modify tests: `test_storage_schemas.py`, `test_security_robustness_regressions.py` (core), `test_retrieval_engine.py` (engine), `test_task_registry.py`, `test_observability.py` (runtime) import from the real module instead of the deleted shim, or drop the cases that only covered deleted code
- Modify docs: `packages/harborrag-engine/README.md`, `docs/developers/testing/README.md`, `docs/users/upgrading/2.0.0-reference.md` where they name a deleted module

**Interfaces:**
- Consumes: nothing from Task 1.
- Produces: no new names. `harborrag_runtime.execution.task_registry.IngestionTaskRegistry` and `harborrag_runtime.observability.stage_observation` are the surviving homes of the two shims' contents.

- [ ] **Step 1: Prove each target is unreferenced**

Run, for every deleted module and symbol: `grep -rnw --include='*.py' '<name>' packages/*/src`
Expected: matches only inside the file being deleted and `__init__.py` re-export lines.

- [ ] **Step 2: Delete the files and symbols; remove their re-exports from the owning `__init__.py`**

- [ ] **Step 3: Repoint or delete the tests listed above**

- [ ] **Step 4: Run the gates**

Run: `uv run pytest packages/harborrag-core/tests packages/harborrag-engine/tests packages/harborrag-runtime/tests packages/harborrag-adapters/tests/repositories/unit && uv run lint-imports && uv run ruff check . && uv run mypy`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add -A
git commit -m "chore: delete modules and symbols with no production use"
```

### Task 3: Build one `harborrag` wheel and one `harborrag-mcp-server` wheel

**Files:**
- Modify: `pyproject.toml` (root)
- Delete: `packages/harborrag/pyproject.toml`, `packages/harborrag-core/pyproject.toml`, `packages/harborrag-adapters/pyproject.toml`, `packages/harborrag-engine/pyproject.toml`, `packages/harborrag-memory/pyproject.toml`, `packages/harborrag-runtime/pyproject.toml`, `packages/harborrag-app/pyproject.toml`, and each of those folders' `LICENSE`
- Modify: `packages/harborrag-mcp-server/pyproject.toml`, `uv.lock`
- Modify: `scripts/check_package_install.py`
- Test: `tests/test_distribution_layout.py` (new)

**Interfaces:**
- Produces: distribution `harborrag` 2.0.0, console script `harborrag = "harborrag_app.cli.main:main"`, built from the root.
- Produces: `harborrag` extras: every extra `harborrag-adapters` has today under the same name except `langchain`, `test` and `dev`; plus `api` (from app), `temporal` (from runtime), `reader`, `chat`, `production`, `local`, `server`, `all`. `local` additionally includes `postgres` and `temporal`. The extras `cli`, `memory`, `durable` and `mcp` do not exist.
- Produces: distribution `harborrag-mcp-server` 2.0.0 with `dependencies = ["harborrag==2.0.0", "fastmcp>=4.1.2,<5", "jsonschema>=4.26,<5", "pydantic>=2.12,<3", "pyyaml>=6.0.2,<7"]`, extras `reader = ["harborrag[reader]==2.0.0"]` and `ui = ["fastmcp[apps]>=4.1.2,<5"]`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_distribution_layout.py
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAYERS = ("harborrag", "harborrag_core", "harborrag_adapters", "harborrag_engine",
          "harborrag_memory", "harborrag_runtime", "harborrag_app")


def _toml(path: str) -> dict:
    return tomllib.loads((ROOT / path).read_text(encoding="utf-8"))


def test_only_two_distributions_are_declared() -> None:
    declared = sorted(p.relative_to(ROOT).as_posix() for p in ROOT.glob("packages/*/pyproject.toml"))
    assert declared == ["packages/harborrag-mcp-server/pyproject.toml"]
    assert _toml("pyproject.toml")["project"]["name"] == "harborrag"


def test_root_wheel_ships_every_layer() -> None:
    packages = _toml("pyproject.toml")["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
    assert sorted(Path(p).name for p in packages) == sorted(LAYERS)
    assert all((ROOT / p / "__init__.py").is_file() for p in packages)


def test_mcp_server_pins_the_product_wheel_exactly() -> None:
    version = _toml("pyproject.toml")["project"]["version"]
    mcp = _toml("packages/harborrag-mcp-server/pyproject.toml")["project"]
    assert mcp["version"] == version
    assert f"harborrag=={version}" in mcp["dependencies"]
    assert not [d for d in mcp["dependencies"] if d.startswith("harborrag-")]


def test_no_extra_refers_to_a_removed_distribution() -> None:
    extras = _toml("pyproject.toml")["project"]["optional-dependencies"]
    flat = [requirement for values in extras.values() for requirement in values]
    assert not [r for r in flat if r.startswith(("harborrag-", "langchain-core"))]
    assert not {"cli", "memory", "durable", "mcp"} & extras.keys()
    assert {"asyncpg>=0.30,<1", "temporalio>=1.37,<2"} <= set(extras["local"])
```

- [ ] **Step 2: Run it to verify it fails**

Run: `uv run pytest tests/test_distribution_layout.py -n 0`
Expected: FAIL on the first assertion (eight `pyproject.toml` files found).

- [ ] **Step 3: Rewrite the root `pyproject.toml` project and build sections**

Build backend `hatchling`. `[tool.hatch.build.targets.wheel] packages` lists the seven `packages/<dist>/src/<import_name>` paths. `[tool.hatch.build.targets.sdist] only-include = ["packages", "README.md", "LICENSE", "pyproject.toml"]` with `exclude = ["packages/*/tests", "packages/harborrag-mcp-server"]`. `dependencies` is the union of the base dependencies of core, adapters, engine, runtime and app after Task 1, with first-party pins dropped. Extras are flattened to third-party requirements only (no self-referencing `harborrag[...]`), so `uv export --extra` works for the Dockerfiles. The existing `dev` and `docs` extras move to `[dependency-groups]` so they are not published. `[tool.uv] package = true`; `[tool.uv.workspace] members = ["packages/harborrag-mcp-server"]`; `[tool.uv.sources]` keeps only `harborrag = { workspace = true }`. Keep `[tool.mypy]`, `[tool.pytest.ini_options]`, `[tool.coverage.*]` and `[tool.ruff]` unchanged.

- [ ] **Step 4: Delete the seven layer `pyproject.toml` files, rewrite the MCP server's dependencies per Interfaces, run `uv lock` and `uv sync --all-packages --all-extras`**

- [ ] **Step 5: Run the layout test**

Run: `uv run pytest tests/test_distribution_layout.py -n 0`
Expected: PASS.

- [ ] **Step 6: Reduce `scripts/check_package_install.py` to the two distributions**

`MODULES` becomes `{"harborrag": ["harborrag", "harborrag_core", "harborrag_adapters.connectors.registry", "harborrag_engine", "harborrag_memory", "harborrag_runtime.sdk", "harborrag_app.cli.main"], "harborrag-mcp-server": ["harborrag_mcp_server", "harborrag_mcp_server.__main__"]}`. The `__all__` sweep keeps `harborrag`, `harborrag_runtime` and `harborrag_memory`.

- [ ] **Step 7: Wheel smoke test**

Run: `rm -rf dist && uv build --all-packages --wheel && python scripts/check_package_install.py harborrag --wheel-dir dist && python scripts/check_package_install.py harborrag-mcp-server --wheel-dir dist && ls dist`
Expected: exactly `harborrag-2.0.0-py3-none-any.whl` and `harborrag_mcp_server-2.0.0-py3-none-any.whl`; both checks exit 0.

- [ ] **Step 8: Full suite and commit**

Run: `uv run pytest && uv run lint-imports && uv run ruff check . && uv run mypy`

```bash
git add -A
git commit -m "build: publish harborrag and harborrag-mcp-server as the only distributions"
```

### Task 4: Release tooling, CI and container builds

**Files:**
- Modify: `release_support/config.py`, `release_support/versions.py`, `release_support/cli.py`, `release_support/workflows.py`, and their tests under `tests/`
- Modify: `.github/workflows/publish.yml`, `.github/workflows/test.yml`, `.github/workflows/contract.yml`
- Modify: `scripts/check_dependency_direction.py`, `Makefile`, `.coderabbit.yaml`
- Modify: `deploy/docker/Dockerfile.{api,cli,mcp,mcp-ui,temporal-worker,temporal-worker.gpu}`

**Interfaces:**
- Consumes: the two distributions and extras from Task 3.
- Produces: `release_support.config.PACKAGES` with exactly two keys in publish order, `"harborrag"` (`path "."`, `pyproject "pyproject.toml"`) then `"harborrag-mcp-server"`; `WORKSPACE_PACKAGE` is removed. Tags remain `harborrag-v<version>` and `harborrag-mcp-server-v<version>`.
- Produces: `publish.yml` with one job triggered by the `harborrag-v*` release only, running `uv build --all-packages`, then uploading `harborrag` and, only after it succeeds, `harborrag-mcp-server`, both with skip-existing so a rerun completes a partial publish. A `workflow_dispatch` trigger takes a tag input.

- [ ] **Step 1: Update the release tests first**

In the existing release tests, change the expected package list to the two names, assert that `versions.py` rewrites the single `harborrag==<version>` pin (and its `reader` extra) in `packages/harborrag-mcp-server/pyproject.toml`, and add:

```python
def test_publish_workflow_uploads_the_product_wheel_before_the_mcp_server() -> None:
    text = (REPOSITORY_ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    assert text.index("dist/harborrag-") < text.index("dist/harborrag_mcp_server-")
    assert "workflow_dispatch" in text
    assert text.count("skip-existing: true") == 2
```

Run: `uv run pytest tests -k "release or publish or workflow" -n 0`
Expected: FAIL.

- [ ] **Step 2: Change `release_support/` and `publish.yml` to the Interfaces block; rerun until green**

- [ ] **Step 3: CI matrices**

`test.yml`: the bare-wheel matrix becomes `[harborrag, harborrag-mcp-server]`. The test matrix keeps its eight entries, because the eight `packages/*/tests` folders remain, and installs with `uv sync --all-packages --all-extras`. `contract.yml` installs `-e .` and `-e packages/harborrag-mcp-server` in place of the eight editable installs.

- [ ] **Step 4: `Makefile` `bootstrap`, `scripts/check_dependency_direction.py`, `.coderabbit.yaml`**

`bootstrap` becomes `uv sync --all-packages --all-extras`. `check_dependency_direction.py` keeps checking import directions between the seven import packages and drops its distribution-name map and the per-package `pyproject.toml` checks.

- [ ] **Step 5: Dockerfiles**

Each image copies `pyproject.toml uv.lock README.md LICENSE` and the layer `__init__.py` files, exports the lock with `uv export --frozen --no-dev --no-emit-workspace --extra <extras>`, and installs `-e '.[<extras>]'`: `api,production` for the API, `production` for the CLI, `production,temporal,parsers,pdf-liteparse,tables,chunking,redis,langfuse,opentelemetry` for the workers (keeping whatever extra set each file names today), and `reader` plus `-e packages/harborrag-mcp-server` for the MCP images. No `COPY packages/harborrag-<layer>/pyproject.toml` line remains.

- [ ] **Step 6: Verify**

Run: `uv run pytest tests && docker build -f deploy/docker/Dockerfile.api -t harborrag-api:plan-check . && docker build -f deploy/docker/Dockerfile.mcp -t harborrag-mcp:plan-check . && docker run --rm harborrag-api:plan-check python -c "import harborrag_app.api.serve"`
Expected: tests pass, both images build, the import exits 0. If Docker is unavailable, record that the image builds were not run.

- [ ] **Step 7: Commit**

```bash
git add -A
git commit -m "ci: release and build two distributions from one publish job"
```

### Task 5: Documentation and changelog

**Files:**
- Modify: `README.md`, `packages/harborrag/README.md`, `packages/harborrag-{core,adapters,engine,memory,runtime,app}/README.md`, `packages/harborrag-mcp-server/README.md`
- Modify: `docs/getting-started/installation.md`, `docs/users/python-sdk/README.md`, `docs/users/upgrading/2.0.0.md`, `docs/developers/architecture/README.md`, `docs/developers/checkout-quick-start.md`, `docs/developers/deployment/README.md`, `CONTRIBUTING.md`, `CHANGELOG.md`

**Interfaces:**
- Consumes: extras list from Task 3.

- [ ] **Step 1: Installation guide**

Replace "Install individual packages" with one table of `harborrag` extras and the line `pip install "harborrag-mcp-server[reader]"` for an MCP-only host. State that `harborrag_core`, `harborrag_adapters`, `harborrag_engine`, `harborrag_memory`, `harborrag_runtime` and `harborrag_app` are import packages inside the `harborrag` distribution, and that only names exported by `harborrag` are covered by semantic versioning.

- [ ] **Step 2: Layer READMEs**

Each of the six layer READMEs drops its `pip install harborrag-<layer>` section and opens with: "This is an internal layer of the `harborrag` distribution. It is not published separately."

- [ ] **Step 3: Upgrade guide and changelog**

`docs/users/upgrading/2.0.0.md` gains a section "Packages: eight became two" with this mapping:

| 2.0.0a2 requirement | 2.0.0 requirement |
| --- | --- |
| `harborrag-core`, `harborrag-engine`, `harborrag-memory`, `harborrag-runtime`, `harborrag-app` | `harborrag` |
| `harborrag-adapters[X]` | `harborrag[X]` |
| `harborrag-runtime[temporal]`, `harborrag-app[durable]` | `harborrag[temporal]` |
| `harborrag-app[api]` | `harborrag[api]` |
| `harborrag[cli]`, `harborrag[memory]` | `harborrag` |
| `harborrag[mcp]` | `harborrag-mcp-server[reader]` |

and the instruction to `pip uninstall` the six old distributions before installing 2.0.0 into an existing environment, because the new wheel owns the same files. `CHANGELOG.md` 2.0.0 gains one **Breaking** entry for the package change, one for the removal of `HarborRAG.memory` and the `HARBORRAG_MEMORY_*` settings, and loses its per-layer subsection headings in favour of `harborrag` and `harborrag-mcp-server`.

- [ ] **Step 4: Check links and commit**

Run: `grep -rnE "pip install [\"']?harborrag-(core|adapters|engine|memory|runtime|app)" README.md docs packages/*/README.md CONTRIBUTING.md`
Expected: no output outside the mapping table in the upgrade guide.

```bash
git add -A
git commit -m "docs: describe the two-distribution install and the removed memory SDK"
```

### Task 6: Whole-branch verification

- [ ] **Step 1:** `uv sync --all-packages --all-extras && uv run pytest` — expected: pass, coverage gate at 90% still met (if the gate drops because well-covered dead code left, report the number instead of lowering the gate).
- [ ] **Step 2:** `uv run lint-imports && uv run ruff check . && uv run mypy` — expected: clean.
- [ ] **Step 3:** `rm -rf dist && uv build --all-packages && ls dist` — expected: two wheels and two sdists; then both `check_package_install.py` runs exit 0.
- [ ] **Step 4:** `make openapi` and compare with the pre-branch document — expected: no difference, since no HTTP route changed.
- [ ] **Step 5:** Push the branch and open a draft pull request against `dev/v2.0.0` listing what was not verified.
