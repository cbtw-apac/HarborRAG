# Testing

This page shows where HarborRAG's tests live, how to run them, which markers exist, and how to
run the opt-in checks against real systems. The suite runs on
[pytest](https://docs.pytest.org/en/stable/); the default run needs no network, Docker, cloud
account, paid API, ambient credentials or model download.

## Test ownership

Each package tests its own behaviour:

```text
tests/                                repository-wide and website tests
packages/harborrag-core/tests/        core contracts and schemas
packages/harborrag-adapters/tests/    connectors, parsers, models, repositories
packages/harborrag-engine/tests/      engine policy, tools, utilities and retrieval
packages/harborrag-runtime/tests/     config loaders and runtime boundaries
packages/harborrag-app/tests/         CLI, HTTP and app boundaries
packages/harborrag-mcp-server/tests/  MCP boundaries
packages/harborrag/tests/             meta-package exports
```

A test sits in the lowest package whose code it imports. The retrieval tests that need only
core and engine are in `packages/harborrag-engine/tests/retrieval/`, and the in-memory fakes
they share ship in `harborrag_engine.testing.retrieval_fakes`, so the runtime tests that
also need those fakes import them from there. A fake that needs the runtime or an adapter
stays in that package's test support.

## Run the tests

Install the [development tools](../checkout-quick-start.md#1-install-the-development-tools),
then run the default suite from the checkout root:

```bash
uv run pytest
```

| Goal | Command |
| --- | --- |
| Run one package's suite | `uv run make test-package PACKAGE=harborrag-adapters` |
| Check the coverage gate | `uv run make coverage` |
| Generate a browsable coverage report | `uv run make coverage-html` |

For live dependencies, use the [opt-in smoke checks](#real-system-smoke-checks).

By default pytest deselects tests marked `integration`, `e2e` or `smoke`, and runs on eight
[pytest-xdist](https://pytest-xdist.readthedocs.io/en/stable/) workers. Pass `-n 0` to run
serially. Pytest settings, test paths, markers, warning filters and the coverage source list
are in the root `pyproject.toml`.

While you develop, run the narrowest path that covers your change:

```bash
uv run pytest packages/harborrag-adapters/tests/connectors/unit/
uv run pytest packages/harborrag-runtime/tests/test_connector_config/
```

A `-m` expression on the command line replaces the default selection rather than adding to
it, so repeat the default exclusions when you add your own:

```bash
uv run pytest -m "not integration and not e2e and not smoke and not slow"
```

## Coverage

`make coverage` measures branch coverage over every package's `src/` folder and fails below
90%. Tests, virtual environments, generated caches and reports are omitted.

Do not add broad `pragma: no cover` exclusions for testable logic. Abstract methods,
protocols, `TYPE_CHECKING` branches and `raise NotImplementedError` lines are already
excluded.

## Markers

The markers registered in `pyproject.toml` are:

| Marker | Use |
| --- | --- |
| `unit` | Fast, isolated, no I/O |
| `contract` | Port or protocol conformance suite |
| `integration` | Real adapter against a real backend |
| `smoke` | Minimal post-deploy liveness check |
| `e2e` | Full-stack scenario |
| `slow` | Slow test; deselect it with the full expression shown in [Run the tests](#run-the-tests) |
| `blackbox` | Public API behaviour only |
| `graybox` | Public behaviour plus observable internal signals |
| `whitebox` | Internal architecture and contract behaviour |
| `requires_deps` | Needs an optional dependency |
| `workflow` | Validates a GitHub Actions workflow |
| `chaos` | Deterministic fault injection and recovery |
| `performance` | Bounded local performance and concurrency |
| `load` | Correctness-oriented local micro-load |
| `acl` | Access-control release gate, beside the layer marker; see [ACL release gates](#acl-release-gates) |

## Adapter test strategy

The adapter suite is organized by production module first, then by test type: unit,
integration, contract, failure, security, chaos, performance or smoke. Test a provider
implementation against a deterministic fake SDK, HTTP or database dependency:

1. Build the real adapter with validated configuration.
2. Exercise its public contract and lifecycle.
3. Assert the normalized Harbor outputs.
4. Assert the outbound provider request or query.
5. Cover tenant separation, redaction, retryability, limits, conflicts and partial failures.

Avoid asserting private implementation details when a public request, result or telemetry
event captures the same invariant.

## Real-system smoke checks

Standalone scripts in each `packages/<package>/tests/<module>/smoke/` folder check a real
system: a source, a paid model provider, a local service or a heavyweight model. They are
manual and opt-in, and may read private content. Pytest never collects them, because their
names do not match `test_*.py`; the `test_*.py` files beside some of them are ordinary tests
of the smoke helpers. Run the scripts with the workspace's Python environment.

The scripts read credentials from the git-ignored `env/` folder, which
`scripts/deployment/dev.sh bootstrap` creates from the templates in `env-example/`; first-time
setup is in the [Quick Start](../../getting-started/quick-start.md). Connector checks read
`env/.env.connector` and `env/.env.parser`, or only the file `HARBOR_SMOKE_ENV_FILE` names
when it is set. Model and repository checks read the file that
`HARBOR_SMOKE_ENV_FILE` names, or a repository-root `.env` when it is unset, and never replace
a variable you already exported. Never commit populated files.

Connector checks:

```bash
python packages/harborrag-adapters/tests/connectors/smoke/local.py
python packages/harborrag-adapters/tests/connectors/smoke/jira.py
python packages/harborrag-adapters/tests/connectors/smoke/run_all.py
```

Model checks need a provider for each family, which `env/.env.models` does not set. Put the
values in a file of their own, as the
[model smoke README](../../../packages/harborrag-adapters/tests/models/smoke/README.md)
describes:

```bash
HARBOR_SMOKE_ENV_FILE=env/.env.models-smoke python packages/harborrag-adapters/tests/models/smoke/chat.py
HARBOR_SMOKE_ENV_FILE=env/.env.models-smoke python packages/harborrag-adapters/tests/models/smoke/embed.py
HARBOR_SMOKE_ENV_FILE=env/.env.models-smoke python packages/harborrag-adapters/tests/models/smoke/rerank.py
```

Parser check, on a PDF of your own:

```bash
python packages/harborrag-adapters/tests/parsers/smoke/parse_file.py path/to/report.pdf --pdf-profile fast
```

Repository checks, against the local data services:

```bash
scripts/deployment/dev.sh data
HARBOR_SMOKE_ENV_FILE=env/.env.database \
  python packages/harborrag-adapters/tests/repositories/smoke/run_all.py
```

The deployed ingestion smoke covers chunk content, PostgreSQL publication, Qdrant retrieval,
FalkorDB traversal and Temporal runtime state; its
[README](../../../packages/harborrag-runtime/tests/runtime_ingestion/smoke/README.md) lists
the prerequisites:

```bash
python packages/harborrag-runtime/tests/runtime_ingestion/smoke/ingestion_flow.py
```

A smoke script that exits with code 2 found its prerequisites missing or unconfigured; that is
not a successful provider check. Start with the
[`harborrag-adapters` test index](../../../packages/harborrag-adapters/tests/README.md), then
follow the owning module's `smoke/README.md` for advanced setup, safety rules and
target-specific variables.

Graph evaluation gates the FalkorDB knowledge graph with a conformance census, structural
health and build-to-build regression; see its
[README](../../../packages/harborrag-runtime/tests/graph_eval/README.md). Its pure modules
are covered by ordinary collected tests in `graph_eval/unit/`; only the live scripts sit
outside collection:

```bash
python packages/harborrag-runtime/tests/graph_eval/smoke/graph_health.py
```

## ACL release gates

The access-control tests carry the `acl` marker beside their layer marker. On full runs the
`acl-gates` matrix handles adapters, runtime and the remaining ACL tests in three isolated
jobs. Package and website jobs exclude the same marker to avoid repeating these tests. Each has
its own throwaway PostgreSQL 15, Qdrant 1.18.3 and FalkorDB 4.20.1 containers. A job runs its
`acl and not integration` tests on four workers, then its `acl and integration` tests serially,
because those share the containers. A test outside `integration` that needs PostgreSQL carries
`xdist_group("acl_postgres")`, which keeps the server-wide roles on one worker. Both runs set
`HARBORRAG_ACL_STRICT=1`. In that mode a skipped `acl` test fails the run, so a missing backend
cannot pass unnoticed.
Without it, a test whose backend variable is unset fails when `CI` is set and is skipped
otherwise.

To run the whole group in one serial run, point the three variables at disposable services the
tests may change at will. The PostgreSQL login must be able to create databases and roles:

```bash
HARBORRAG_ACL_STRICT=1 \
HARBORRAG_PROMTOOL_IMAGE=prom/prometheus:v3.13.1 \
HARBORRAG_ACL_TEST_POSTGRES_URL=postgresql+asyncpg://<user>:<password>@127.0.0.1:5432/harborrag_acl \
HARBORRAG_ACL_TEST_QDRANT_URL=http://127.0.0.1:6333 \
HARBORRAG_ACL_TEST_FALKORDB_URL=redis://127.0.0.1:6379 \
  uv run python -m pytest packages tests -m acl -n 0 -p no:cacheprovider
```

Run only one pytest session at a time on a PostgreSQL server. Each session copies a template
database of its own, but login roles belong to the whole server. Each test that lets a role log
in sets a new password for it, which locks out another session that uses the role.

The server must be a disposable one, because its own log can hold a login password the tests
generated. With `log_statement = all` it logs bound parameters, and a role change that fails is
logged with its `ALTER ROLE` statement.

A session that is killed leaves its template database, `harborrag_acl_template_<worker>_<random>`,
and the copies its running tests made, `harborrag_acl_<random>`. Recreate the server, or drop each
one while no session runs:

```sql
DROP DATABASE "harborrag_acl_template_main_0123456789abcdef" WITH (FORCE);
```

In strict mode, a run of `-m acl` must also select at least one test of each layer: `unit`,
`contract`, `integration`, `graybox`, `chaos` and `e2e`. A missing layer stops the run with a
usage error that names it, and so does any `-n` other than `-n 0`. A narrowed run, such as
one with `-k`, `--lf` or a subset of the paths, can miss a layer too, so leave
`HARBORRAG_ACL_STRICT` unset when you run part of the group. The check applies only to `-m acl`
exactly, so the `runtime` job of `acl-gates` makes it once for the whole group, by collecting
the tests without running them. A strict run of one folder, such as `make acl-e2e`, sets
`HARBORRAG_ACL_REQUIRED_LAYERS` to the layers that folder holds, such as `unit,e2e`, and the
check then requires only those. An empty value or an unknown layer name stops a strict run
with a usage error.

A module that skips itself while pytest imports it never reaches the strict check, because
pytest drops the whole module. `tests/test_acl_strict_skips.py` therefore fails when a module
that holds an `acl` test, or a `conftest.py` above it, calls `pytest.importorskip` or
`pytest.skip` outside a function, or when an `acl` test, class or `pytest.param` case carries
a `skip` or `skipif` mark. Skip inside a fixture or the test body instead, where strict mode
turns the skip into a failure.

`BYPASS_TESTS` in `packages/harborrag-core/src/harborrag_core/testing/acl_bypass.py` maps
each bypass attempt the access-control requirements list to the tests that prove it closed.
`tests/test_acl_bypass_coverage.py` fails when a row names no test, or names a test that no
longer exists or carries no `acl` marker. When you rename, move or delete a mapped test, edit
its row in `acl_bypass.py` in the same change.

### Reset the test tenants on a development stack

`harborrag acl canary-reset --yes` puts the two test tenants of a running development stack,
`CANARY-TENANT-A` and `CANARY-TENANT-B`, back to the canary corpus. It restores their users,
groups, memberships, grants and keys, and the projects, sources and documents the corpus
names. It touches no other tenant.

Check these settings before running the reset.

- The development stack is up, and the CLI reaches its PostgreSQL through
  `HARBORRAG_CONTROL_DB_URL`, exported or as a line in `env/.env.database`.
- `HARBORRAG_MANAGEMENT_DATABASE_DSN_FILE` points to a mode `0600` file containing the
  management DSN. The reset uses that login for access changes and local operations.
  The management DSN, control URL and optional `HARBORRAG_ACCESS_DB_URL` must all specify
  the same driver, host, port, database name and query options. Login credentials may differ.
- `HARBORRAG_ENV` is `dev`, exported or as a line in `env/.env.api`. The reset refuses to
  run when it names another environment, and also when nothing names it.
  `scripts/deployment/dev.sh` copies the line from `env-example/.env.api.example`.
- `HARBORRAG_LOCAL_SOURCE_ROOT` names the folder the workers read local sources from, such
  as `/data/sources`. Export it for the reset only: while it is set, the CLI refuses
  `local_file` connections to folders outside it.
- `LOCAL_SOURCE_PATH` in `env/.env.connector` names a folder that exists and that you can
  write to. The stack mounts that folder into its workers. The setting has no default: when
  it is missing or blank, the stack mounts no folder and the reset stops. If
  `CONNECTOR_ENV_FILE` names another file than `env/.env.connector`, export it for the reset
  as you did for `scripts/deployment/dev.sh`. The reset stops when that file is missing.

Run the command from the checkout root.

```bash
harborrag acl canary-reset --yes
```

Before it revokes any key, the command checks that it can write the keys file's folder, the
canary folder and every folder in it. Use a POSIX mount with directory-relative file
operations. The reset refuses links, special files and entries owned by another user.
It also stops if a file occupies a tenant or source folder, or a directory occupies a
document path.
It checks project and connection names together across both tenants before repairing
any connection. For example, only `canary-internal-eng/extra` is removable. A connection
called `extra` in a different project stops the reset.

The command stops if a connection is being removed, uses a connector other than
`local_file`, or has an ingestion that has not ended. After checking all connections, it
restores the expected folder, `fail_on_error` and `checksum_mode` for each source it keeps.

The reset writes the corpus documents to `.harborrag-acl-canary/<tenant>/<source>/` inside
the mounted folder, with folders at mode 0755 and files at 0644 so the workers' own user can
read them. The website build and the default workspace connection skip hidden folders, so
these files are never published. Each source is scanned until it holds exactly its
documents. Each run must find every file, and the runs must index every file the reset
changed, so workers that read an empty, stale or wrong folder fail the reset. A search
narrowed to the source must then return each document's current text. The command prints
the tenants, the number of keys, admin keys, projects and sources, the keys file and the
snapshot digest. It never prints a key.

Two resets in a row give the same snapshot digest. Users and groups that a test added stay,
because a user cannot be deleted. The snapshot lists them, so the digest changes once a test
adds one.

Each source's ingestion, and each source removal, waits at most ten minutes in all. A read
the stack does not answer by then is cancelled, and a write is never cut short. A run still
going at the end is left running, and the message gives the command that cancels it. A
removal still going is named by its job, and the command can take a little longer to exit
while that removal ends in the background. The API retries a removal that failed, and the
reset refuses to run until the connection is gone. The message gives the command that shows
when it is.

If resetting the tenants fails, the command tries to revoke every key it issued and
leaves the keys file as it was. When some keys could not be revoked, the message says
how many, and the next reset revokes them.
The old file may then hold revoked keys, so run the reset again. Interrupting it with Ctrl-C
exits with code 130, revokes nothing and writes no keys file. The keys it issued so far stay
valid with their raw values lost, and the old file may hold revoked keys, so run the reset
again then too.

If writing fails before the atomic rename, the previous file remains and the newly
issued keys are valid but their raw values are lost. Run the reset again.
If the directory sync fails after the rename, the new keys are already live in the
file. Check the file after any crash because the rename might not have persisted.

The reset closes its connections to the control database when it ends. If closing fails
after a reset that succeeded, the command still writes the keys file, then exits 1 with a
message that the keys in the file are live and names the error's type. The file is
complete, so there is nothing to run again. If closing fails after a reset that failed
part way, the message adds that to what it says about the revoked keys. After a refusal, or
when the keys file could not be written, only a warning says that closing failed.

A reset that fails after it reached the stack prints the warnings logged so far, then its
error. A warning gives the error's type for a store that did not close, and the ID of a key
that could not be revoked. None shows a raw key.

### The keys file

The reset writes every new raw key to `.harborrag/acl-canary/keys.json` under the checkout,
or to the file `--keys-out` names. The file has mode 0600, and each run replaces it in one
step. Git ignores it only at the checkout root, so keep the default there. `issued_at` is
when the reset started, and `expires_at` is 7 days later, the earliest any of its keys
expires. Both are UTC. Its shape:

```json
{
  "version": 1,
  "environment": "dev",
  "issued_at": "<UTC time the reset started>",
  "expires_at": "<UTC time 7 days later>",
  "tenants": ["CANARY-TENANT-A", "CANARY-TENANT-B"],
  "keys": {"<key name>": "<raw key>"},
  "admin_keys": {"<tenant>": "<raw key>"},
  "project_ids": {"<project key>": "<project id>"},
  "source_ids": {"<source key>": "<source id>"},
  "snapshot": "<snapshot digest>"
}
```

### The HTTP end-to-end suites

`packages/harborrag-app/tests/acl_e2e/` sends a request to every HTTP route the API serves,
with every canary key. Each answer must have its expected status. Every response, including
an error, is checked for forbidden canary tokens and ordinary corpus notes.
A 404 must read exactly as the answer to the same
request naming unknown IDs. Every passage, citation or listed connection must name exactly
one source, a source the key reads, and the one source or project the request names when it
names one. A passage that names no source fails, whatever the other passages hold. The same
folder holds the access-control demo, one test per step, the outage tests and the check
that logs and traces hold no document text or key. The expected status of each route and
key is in `e2e_expected.py`, and the one request the matrix sends to each route is in
`MATRIX_REQUESTS` in `e2e_target.py`. A new route needs an entry in both, or
`test_http_matrix_tables.py` fails.

Missing or invalid keys receive 401 before tenant validation. With a valid key an invisible,
overlong or NUL-containing tenant receives 422. A malformed JSON body receives 422 during
parsing, before authentication. The suite checks project scope in both JSON and streamed
chat answers, including the text of the answer and its citations.

| Check | In process | Development stack |
| --- | --- | --- |
| HTTP matrix, chat sessions and grant demo | Yes | Yes |
| PostgreSQL outage | Search login proxy | Optional container restart |
| Qdrant outage, cache isolation, interrupted writes and captured logs and traces | Yes | No |
| MCP search during a PostgreSQL outage | No | Optional |
| Same answers over HTTP and MCP | No; `acl-gates` runs them in process | With `HARBORRAG_E2E_MCP_URL` set |

#### Run in process

The unit tests in `test_http_matrix_tables.py` and `test_http_checks.py` need no services.
The other tests carry the `e2e` and `acl` markers. `make acl-e2e` runs them serially, and the
`acl-gates` job keeps them on one worker through their `acl_postgres` group. Leave
`HARBORRAG_E2E_API_URL` unset. Use disposable PostgreSQL and Qdrant
instances. The tests create databases and change login roles on the PostgreSQL server.
They use a private Qdrant namespace and simulate outages by cutting local proxies. While
only the search login is cut, the admin routes and the list of chat sessions still answer a
cached key for one cache window, so the outage tests wait that long before they expect `503`
there.

```bash
export HARBORRAG_ACL_TEST_POSTGRES_URL='postgresql+asyncpg://<user>:<password>@127.0.0.1:5432/harborrag_acl'
export HARBORRAG_ACL_TEST_QDRANT_URL=http://127.0.0.1:6333
make acl-e2e PYTEST=.venv/bin/pytest
```

#### Run on a development stack

Use an isolated development stack. [Reset the test tenants](#reset-the-test-tenants-on-a-development-stack)
first. Set `HARBORRAG_CONTROL_DB_URL`, `HARBORRAG_QDRANT_URL` and
`HARBORRAG_STORAGE_NAMESPACE_PREFIX` to the same stores used by that API. Set
`HARBORRAG_E2E_KEYS_FILE` if the reset used a custom keys file. Relative paths resolve
from the checkout root. The suites cannot read the API's `HARBORRAG_ACCESS_CACHE_TTL_SECONDS`,
so they give each change of access 60 seconds to show, the longest that setting allows, plus a
few seconds of margin. A stack that sets less needs no change here.

```bash
unset HARBORRAG_ACL_STRICT HARBORRAG_E2E_POSTGRES_STOP_COMMAND HARBORRAG_E2E_POSTGRES_START_COMMAND
export HARBORRAG_E2E_API_URL=http://127.0.0.1:8000
make acl-e2e PYTEST=.venv/bin/pytest
```

The stack run skips the in-process checks and leaves PostgreSQL running by default.
Strict mode treats those skips as failures. The demo changes grants and issues temporary
keys. The suite records the existing IDs before each temporary write. If a response
is lost, cleanup uses the admin lists to identify the new records and restores HR's grant on
the `employees` source only if it is missing. If the admin API stays unreachable, reset the
test tenants before rerunning. The stack retains the reusable user `demo.hr@example.com` and
an answered chat session for `hr.user`.

Every run, of the parity suite below too, also leaves the keys it issued, revoked, and the
audit rows of its changes. No command deletes a revoked key or an audit row, and
`harborrag acl canary-reset` only revokes keys. They stay for as long as the stack keeps its
control database.

**Same answers over HTTP and MCP.** Export the URL of the stack's MCP endpoint as well, and
`make acl-e2e` runs the parity suite in `tests/acl/` after the HTTP suites pass:

```bash
export HARBORRAG_E2E_MCP_URL=http://127.0.0.1:8010/mcp
make acl-e2e PYTEST=.venv/bin/pytest
```

It sends each canary key's requests to both transports and compares the answers. It reads
both URLs and `HARBORRAG_E2E_KEYS_FILE` from the exported environment only, never from an
env file. Without `HARBORRAG_E2E_MCP_URL` the target runs the HTTP suites alone. To run
the parity suite by itself, export both URLs and run
`.venv/bin/pytest tests/acl -m e2e -n 0`.

The API allows one user 60 searches a minute by default, so both suites send one user's
searches at least 1.2 seconds apart. The parity suite revokes HR's grant on the `employees`
source and restores it, and leaves the reusable group `mcp-legacy-all` with no grant and no
live key of its own. If a run is interrupted, the next one restores HR's grant and revokes the
leftover keys and grants before it uses either.

**Optional PostgreSQL outage.** This stops the entire database container, including any
Temporal databases it hosts. Use only a dedicated test container whose data survives a
restart. The test requires the local default Docker context, a fixed loopback port for
PostgreSQL and a running container without `--rm` or `tmpfs` mounts. Replace
`acl-test-postgres` with its name. Both commands must name the same container.
Other command forms are refused.

```bash
HARBORRAG_E2E_POSTGRES_STOP_COMMAND='docker stop acl-test-postgres' \
HARBORRAG_E2E_POSTGRES_START_COMMAND='docker start acl-test-postgres' \
  make acl-e2e PYTEST=.venv/bin/pytest
```

`HARBORRAG_E2E_MCP_URL` also adds MCP search to the outage test. Each key must
return its expected search results before the stop and after recovery, and a tool error
without document content while PostgreSQL is down. The suite checks the API caller
against the control database and verifies the container's published port. It restarts
the same container by ID and waits for SQL and `/readyz`.
After a hard interruption, check that the container is running and reset the test tenants
before repeating the run.

#### Check, reset and run in one command

`make acl-e2e-stack` checks a development stack, resets its test tenants, then runs the HTTP
suites and the parity suite against it. The stack must run images built from your checkout,
with the MCP server started. From the checkout root:

```bash
uv run make acl-e2e-stack
```

It runs three steps and stops at the first one that fails:

1. `scripts/acl_e2e_preflight.py` checks the stack and changes nothing. It reads your env
   files as the CLI does. It exits with code 2 and one line that says what to fix when:
   - `HARBORRAG_ENV` is not `dev`, exported or in `env/.env.api`;
   - the API's `/readyz` does not answer 200;
   - the MCP server's `/healthz` does not answer 200;
   - `HARBORRAG_CONTROL_DB_URL` does not name the stack's PostgreSQL;
   - that database's Alembic revision is not your checkout's newest one, so the images
     were built from other code;
   - `HARBORRAG_LOCAL_SOURCE_ROOT` is not set.

   Its HTTP requests stay on this machine. The database it reads is whichever one
   `HARBORRAG_CONTROL_DB_URL` names, and it never prints that URL. Rebuild the images with
   `scripts/deployment/dev.sh up --build`, or start the MCP server with
   `scripts/deployment/mcp.sh --build --http`, as the line says. A database at a revision
   your checkout does not have is ahead of it, and rebuilding from your checkout cannot fix
   that. Rebuild the stack from a checkout at that revision, or restore the database backup.
2. `harborrag acl canary-reset --yes` puts the test tenants back to the canary corpus and
   writes a new keys file, as described in
   [Reset the test tenants on a development stack](#reset-the-test-tenants-on-a-development-stack).
3. pytest runs the tests marked `e2e` and `acl` in `packages/harborrag-app/tests/acl_e2e`
   and `tests/acl`, serially, with strict mode off. The tests that need the in-process app
   skip on a stack.

The target sets `HARBORRAG_E2E_API_URL` to `http://127.0.0.1:8000` and
`HARBORRAG_E2E_MCP_URL` to `http://127.0.0.1:8010/mcp` unless you exported them. Leave
`HARBORRAG_E2E_KEYS_FILE` unset, because the reset writes the default keys file. The other
settings in [Run on a development stack](#run-on-a-development-stack) apply here too, and
PostgreSQL keeps running unless you set both outage commands.

## Quality and documentation checks

The full local quality set is listed in
[Quality gates](../../../CONTRIBUTING.md#quality-gates), and the docs-site build and checks in
[Documentation changes](../../../CONTRIBUTING.md#documentation-changes).
Website tests run on every pull request, including documentation changes.

## CI scope and schedules

Open a draft pull request for fast feedback while committing frequently. Feature pushes
alone do not start CI. A new commit cancels older runs of the same pull request. Pushes
to each `dev/**` branch also supersede older pushes to that branch. Each push to `main`
or `release/**` keeps its own run so a release can verify its exact commit.

| Event | Validation |
| --- | --- |
| Draft opened or updated | Lint, types, website and release tooling, affected package tests without service containers |
| Ready PR to `main`, `release/**` or an unknown target | Full |
| Ready PR to `dev/**` | Full unless an active ruleset requires the merge queue and Test Summary |
| Ready PR to a queued development branch or stacked target | Affected packages and relevant integration tests, with full checks for sensitive or shared changes |
| Merge group, manual test run or push to a landing branch | Full |

Changing a draft to ready for review starts fresh checks. Further commits on a ready
pull request follow the same rules. Title and description edits start no checks. Only
changing the `contract-break-approved` label reruns the API check among label changes.

Changing the target branch starts no checks either, and the results from the old target
stay on the pull request. Update the branch, or close and reopen the pull request, to
check it against the new target before you merge it.

**Full** runs verify wheels in clean environments alongside package, integration and
strict ACL tests. The coverage gate combines their test data and enforces 90% coverage.
On full PRs targeting `main` and pushes to `main`, the per-package XML and HTML reports
use that same combined data.

On reduced runs, the website and release tooling job also runs the root ACL unit
tests. Integration, end-to-end and smoke tests stay out of this job.

**Affected** runs include downstream consumers and optional dependencies. The
**integration** job runs only the selected packages’ integration tests. It starts
PostgreSQL and tests PostgreSQL key storage only when adapters are selected.
**Tooling** changes in a reduced run can omit package tests for docs, the website,
TypeScript and selected root Markdown files. The website and release tools retain their
own coverage floors. A missing diff, shared input, migration or security change selects
every package. This includes the API router and dependency wiring, and the MCP server's
entry point, HTTP routes, key checks, caller lookup, masked tool failures and Explorer.
Drafts still defer service containers.

A stacked target starts with `feat/`, `feature/`, `fix/`, `bugfix/`, `chore/`, `docs/`
or `HARBORRAG-`. The target branch determines scope, regardless of the source branch.
Public forks run the same PR checks without repository secrets.

Ready PRs also check locked dependencies and build the TypeScript client from the API
contract. Merge groups compare the queued schema with the group's base commit.
The `contract-break-approved` label applies only to an individual PR. The queue always
checks the combined change.

Image builds share a runner and a cache per image. A change to an individual
Dockerfile or app source selects the relevant images. Test-only and docs-only changes
can skip builds, except for the root README that the Dockerfiles copy. The MCP check
includes its UI. Landing branch pushes and merge groups build every CPU image.

The coverage page distinguishes a full pass from a successful run of selected checks.
Open **Test Summary** or **Draft tests** for selected scope and elapsed and aggregate
runner seconds for completed jobs. Parallel jobs overlap, so the sum can exceed elapsed
time. Test reports include duration, skips and failures. JUnit XML is retained for five
days. Treat all logs and test artifacts as public.

### Maintainer rollout

Apply the workflow changes to each maintained branch. Confirm that a ready pull request
reports `build-test`, `Test Summary`, `Contract Summary` and `Image Summary` before requiring
these checks in GitHub branch protection. Draft checks have different names.

For busy development branches, a GitHub ruleset can require a merge queue and the
`Test Summary` status check. CI reads the active branch rules on ready PRs. If it cannot
confirm both requirements it runs the full suite on the PR. Every merge group runs full
validation against its queued commit. Verify that the four checks appear on a merge
group before relying on the queue. Workflow edits do not change GitHub branch settings.

The scheduled workflows run from `main`. Times below are Bangkok time (UTC+7).

| When | Check |
| --- | --- |
| Saturday 01:15 | Locked Python dependency audit |
| Saturday 02:15 | Clean CPU container builds and offline smoke tests |
| Saturday 03:15 | Local model load and ingestion performance checks |
| Sunday 02:30 | Bare-wheel installation on Python 3.13 and 3.14 using fresh dependencies |
| Sunday 03:15 | Optional model provider smoke tests |
| Sunday 08:00 | Incremental code review on `main` and the active development branch |
| First day of the month 09:00 | Full code review on the active development branch |
| Second day of the month 04:15 | SQLite snapshot restore, migration and recovery tests |

The workspace lock targets Python 3.12. Use **Extended checks** to repeat a compatibility,
performance or recovery run manually. For paid provider smoke checks, first restrict the
`provider-smoke` environment to `main`. Set its `PROVIDER_SMOKE_ENV` secret to the
[model smoke settings](#real-system-smoke-checks)
for a test account with limited quota, then set the repository variable
`ENABLE_PROVIDER_SMOKE` to `true`. The workflow suppresses provider output.

### Scheduled code review

Treat review output as public. The workflow uploads unencrypted `result.json` and can
open an issue containing high and critical findings, including findings from partial
reviews. Logs can include unreviewed file paths. Follow the
[security policy](../../../SECURITY.md) for suspected vulnerabilities.

Weekly reviews compare `main` and the active development branch against their review
baselines. The monthly full scan targets the active development branch. Set
`OCR_SWEEP_BRANCH` to choose it explicitly. Otherwise the workflow selects the most
recently updated `dev/v*` branch by commit date and falls back to `main` if none exists.
A manual run can select a single branch. Use a trusted workflow ref because the run
uses its review rules and both jobs have write access to repository contents and issues.

Only a complete or unchanged incremental review running from `main` can advance the
marker. Failed items leave the marker unchanged for the next incremental review.
