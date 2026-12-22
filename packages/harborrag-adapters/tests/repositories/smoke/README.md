# Repository smoke checks

These standalone scripts run real storage operations through HarborRAG's repository APIs against
Qdrant. A pass shows that the backend accepts the connection and stores, reads and removes a probe
record. They are opt-in, and pytest never collects them.

Every target must be disposable. Read the shared
[safety rules and exit codes](../../README.md#real-system-smoke-tests) before you point a script
at a service that is not on your machine.

## Before you start

- Run every command from the repository root.
- The scripts need the `qdrant-client` library. The checkout environment in
  [Running HarborRAG from a checkout](../../../../../docs/developers/checkout-quick-start.md)
  installs it with the `production` extra. Without it, a script exits `2` and prints the
  install command:

  ```bash
  uv pip install -e "packages/harborrag-adapters[qdrant]"
  ```

- Start the local data services. `dev.sh bootstrap` creates `env/.env.database` from its template
  if it does not exist; review its ports before `dev.sh data` starts the services:

  ```bash
  scripts/deployment/dev.sh bootstrap
  scripts/deployment/dev.sh data
  ```

## Run the checks

Load the same database settings and run every check:

```bash
HARBOR_SMOKE_ENV_FILE=env/.env.database \
  uv run python packages/harborrag-adapters/tests/repositories/smoke/run_all.py
```

`run_all.py` runs the Qdrant check, which `qdrant.py` also runs on its own. A pass prints one
line in this shape:

```text
Qdrant smoke passed: searched and deleted point='point-<suffix>' in 'repository_probe'
```

`run_all.py` exits `0` when every check passes, `1` when any operation fails, including a service
that is not running, and `2` when a client library is missing.

## What the check does

The default endpoint matches the ports in `deploy/compose/docker-compose.database.yml`.

| Backend | Default endpoint | Operations |
| --- | --- | --- |
| Qdrant | `http://127.0.0.1:6333` | Creates a probe collection, upserts, retrieves and searches a point, then deletes the point and the collection |

## Change the endpoint

| Variable | What it changes |
| --- | --- |
| `HARBOR_SMOKE_QDRANT_URL` | The full Qdrant URL; otherwise `QDRANT_HTTP_PORT` on `127.0.0.1` |
| `HARBOR_SMOKE_QDRANT_COLLECTION`, `HARBOR_SMOKE_QDRANT_PREFIX`, `HARBOR_SMOKE_QDRANT_PREFER_GRPC` | The probe collection name (`repository_probe`), its namespace prefix (`harborrag_smoke`) and gRPC use (`false`) |
