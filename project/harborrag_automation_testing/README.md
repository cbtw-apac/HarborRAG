# HarborRAG Automation Testing

Standalone Playwright + TypeScript automation framework for HarborRAG Web UI and REST API tests.

This folder is intentionally isolated from the application code. All framework code, examples, reports, and test configuration live under `harborrag_automation_testing`.

## Architecture

```text
tests
  -> page objects / API services
  -> reusable clients, fixtures, config, and test data
  -> HarborRAG web app / REST API
```

Key rules:

- Web tests use Page Object Model classes from `src/ui/pages/`.
- API tests use service classes from `src/api/services/`.
- Tests keep assertions and intent; implementation details stay in reusable framework layers.
- Environment values are loaded through `src/config/env.ts`, not directly from `process.env` in tests.
- Secrets are never committed. Use `.env`, `.env.dev`, `.env.qa`, or CI secret injection.

## Installation

```bash
cd harborrag_automation_testing
npm install
npx playwright install
```

## Environment Setup

Create a local `.env` file from `.env.example`.

```bash
cp .env.example .env
```

Windows PowerShell:

```powershell
Copy-Item .env.example .env
```

Required variables:

```env
ENV=dev
BASE_URL=http://localhost:3000
API_BASE_URL=http://localhost:8000
USERNAME=
PASSWORD=
ADMIN_API_TOKEN=
READER_API_TOKEN=
HEADLESS=true
```

See `.env.example` for the full list, including
`FALKOR_*` (direct FalkorDB connection settings), and the
role-scoped `ADMIN_EXPIRED_API_TOKEN` / `READER_EXPIRED_API_TOKEN` used to
test expired-JWT handling per role.

The Jira E2E specs use `HARBORRAG_MCP_URL` and `HARBORRAG_MCP_READER_KEY` (the key of the run tenant), and `QDRANT_URL`;
none has a default. A test whose variable is missing is skipped with a message naming it (it fails on CI, see
`skipIfEnvMissing` in `src/fixtures/EnvGuard.ts`). Qdrant read utilities use `QDRANT_URL`, `QDRANT_API_KEY` (optional),
`QDRANT_COLLECTION`, `QDRANT_TIMEOUT_MS`, and `QDRANT_ENABLED`. The utility is
available from `src/services/qdrant/QdrantClient.ts` and supports collection listing,
collection info, point lookup, scroll, and vector search.

The config loader first reads `.env.<ENV>` and then `.env`. This supports environment-specific files such as:

```text
.env.dev
.env.qa
.env.staging
```

Run against QA on macOS/Linux:

```bash
ENV=qa npx playwright test
```

Run against QA on Windows PowerShell:

```powershell
$env:ENV="qa"; npx playwright test
```

In CI/CD, inject secrets as environment variables or secure secret files. Do not commit `.env` files.

## Atlassian and Temporal Services

Both services are read-only. They are used to check external data, not to change it.

Atlassian (`src/services/atlassian/`, Jira and Confluence REST, Basic auth):

```env
HARBORRAG_V2_JIRA_URL=https://your-site.atlassian.net
HARBORRAG_V2_CONFLUENCE_URL=https://your-site.atlassian.net/wiki
HARBORRAG_V2_ATLASSIAN_EMAIL=
HARBORRAG_V2_ATLASSIAN_API_TOKEN=
HARBORRAG_V2_JIRA_PROJECT_KEY=
HARBORRAG_V2_CONFLUENCE_SPACE_KEY=
```

Temporal (`src/services/temporal/`, gRPC through `@temporalio/client`):

```env
HARBORRAG_TEMPORAL_TARGET=127.0.0.1:7233      # required, gRPC frontend
HARBORRAG_TEMPORAL_NAMESPACE=harborrag        # required
TEMPORAL_UI_URL=http://127.0.0.1:8080         # required, Web UI address
HARBORRAG_TEMPORAL_API_KEY=                   # optional, Temporal Cloud only; a non-empty key enables TLS
```

The first three have no default. The Jira E2E specs skip their tests, naming the missing variable, when one is not set
(they fail on CI). `TemporalService` fails with `Required environment variable ... is missing`. Runs that never touch
Temporal do not need them.
The gRPC SDK talks to the frontend on port 7233. The Jira E2E specs call the Web UI's HTTP API on port 8080.

PostgreSQL control database (`src/services/postgres/`, `pg` driver). Same `POSTGRES_*` names as `deploy/compose`:

```env
POSTGRES_HOST=127.0.0.1
POSTGRES_PORT=5432
POSTGRES_USER=
POSTGRES_PASSWORD=
POSTGRES_DB=harborrag
POSTGRES_TEST_READ_ONLY=true   # default; the server rejects writes from test connections
POSTGRES_POOL_MAX=2
```

The Postgres service is read-only by default. Writes need `POSTGRES_TEST_READ_ONLY=false` and should only run against a throwaway database.

## Test groups by credential and risk

Some HARBORRAG-1348 checks need more than the default principal. They are kept apart so the default run stays safe and repeatable.

| Group | File | Needs | How to run |
| --- | --- | --- | --- |
| Default principal | `http-foundation/HARBORRAG-1348-http-foundation.spec.ts` | Nothing (runs against the local backend, which returns the `dev` principal) | `npx playwright test HARBORRAG-1348-http-foundation --project=api` |
| Role tokens | `http-foundation/HARBORRAG-1348-scoped-token.spec.ts` | `ADMIN_API_TOKEN`, `EDITOR_API_TOKEN`, `READER_API_TOKEN` (tenant-scoped, not wildcard) | `npx playwright test --grep @scoped-token --project=api` |
| Dependency outage | `resilience/HARBORRAG-1348-dependency-outage.spec.ts` | `HARBORRAG_DESTRUCTIVE_TESTS=true` and stop/start commands per dependency | `npx playwright test --grep @destructive --project=api` |

Tags on each test:

- `@HARBORRAG-1348`: the Jira ticket the test belongs to.
- `@scoped-token`: needs a role token.
- `@role-admin`, `@role-editor`, `@role-reader`: which token the test needs.
- `@destructive`: stops a backend dependency. Never run it against a shared environment.
- `@rate-limit`, `@behavior`: the kind of check.

Destructive checks need one stop and one start command per dependency, in `.env` or the shell:

```env
HARBORRAG_DESTRUCTIVE_TESTS=true
HARBORRAG_CONTROL_POSTGRES_STOP=docker compose -f deploy/compose/docker-compose.database.yml --env-file <database env file> stop postgres
HARBORRAG_CONTROL_POSTGRES_START=docker compose -f deploy/compose/docker-compose.database.yml --env-file <database env file> start postgres
HARBORRAG_CONTROL_REDIS_STOP=... stop redis
HARBORRAG_CONTROL_QDRANT_STOP=... stop qdrant
HARBORRAG_CONTROL_GRAPH_STOP=... stop falkordb
HARBORRAG_CONTROL_TEMPORAL_STOP=docker compose -f deploy/compose/docker-compose.temporal.yml --env-file <temporal env file> stop temporal
```

Use the same env files that `scripts/deployment/dev.sh` uses (`DATABASE_ENV_FILE` and the temporal file). Compose needs the variables in those files, so the command fails without `--env-file`. Each START command must be set too.

TC-1348-003 (forced 500) is skipped: the API has no route that forces a 500.

## Running Tests

```bash
npm test
npm run test:web
npm run test:api
npm run test:headed
npm run test:debug
npm run typecheck
npm run lint
npm run format
```

Run one spec:

```bash
npx playwright test tests/acceptance/web/login/login.spec.ts
```

Run one project:

```bash
npx playwright test --project=api
```

View HTML report:

```bash
npm run report            # Playwright HTML report
npm run allure:serve      # Allure report from the last run (needs Java)
npm run allure:generate   # writes ./test-reports/unmanaged/allure-report
```

## Test Runner UI

To browse the Playwright cases from `tests/**/*.spec.ts`, grouped by their real
folder, and run the automated cases from a browser:

```powershell
npm run test:runner
```

Open <http://localhost:4545>. The UI uses English labels, a Dashboard, DEV
environment selection, filters, PDF printing, and runs selected tests with
`--workers=1`.

## Project Structure

```text
docs/                        Notes (jira-labels.md)
postman/                     Postman collections and environments
src/
  api/
    clients/                 Low-level HTTP clients (BaseApiClient, V2ApiClient)
    contract/                OpenAPI schema checks (OpenApiContract)
    models/                  Typed request/response contracts
    services/                API services (XxxService) and ingestion helpers (IngestionRunner, IngestionDocuments)
  e2e/                       Shared by the multi-step E2E specs: RunContext (run id + state file), assertions (isFilled, error envelope, no-attachment-chunk)
  config/                    Environment loading and typed config (env.ts)
  data/
    factories/               Payload and test-data builders (auth)
  fixtures/                  Shared Playwright fixtures (TestFixtures) and EnvGuard (skip a test when .env lacks a variable)
  services/                  Clients of external systems; files are imported directly, there are no index.ts barrels
    falkor/                  Direct FalkorDB access: graph reads, Cypher (GraphSearchConfig), IngestionGraphReader
    qdrant/                  Qdrant read utilities
    atlassian/               Jira and Confluence REST clients, JiraWriter, Jira run data, run state types and document refs for the E2E specs
    mcp/                     MCP client, readers and vector search
    temporal/                Temporal gRPC client and UI HTTP API (workflow status)
    postgres/                PostgreSQL control database: read-only queries and table checks
  ui/
    pages/                   Page Objects and reusable UI interaction classes
  utils/                     Generic helpers with no HarborRAG knowledge (sleep, json-state, sse-events)

File names in src/ are PascalCase (one class or one domain per file); only env.ts and the files in utils/ are lowercase.
tests/
  acceptance/
    api/                     REST API specs (Playwright project "api")
    web/                     Web UI specs (Playwright project "web")
playwright.config.ts
```

Other folders in this project:

```text
./test-runner-ui/                  Browser runner for the Playwright cases
./test-reports/unmanaged/          Run artifacts: playwright-output/, playwright-report/, allure-results/, allure-report/ (set HARBORRAG_RUN_DIR to override)
```

## Verifying against real FalkorDB data

The Jira E2E specs cross-check the API against data read directly from
FalkorDB over the Redis protocol.

- `src/services/falkor/GraphSearchConfig.ts` is the single place holding the Cypher used
  to read FalkorDB (tenant identity, and `ingestedGraphQuery` for the nodes and edges an
  ingestion writes). Update it here if the graph schema changes.
- `src/services/falkor/GraphDataReader.ts` resolves a tenant name to its real
  FalkorDB graph key (`harborrag_tenant_<sha256(tenant)>`).
- `src/services/falkor/IngestionGraphReader.ts` counts and lists the nodes and edges of one
  graph (connector-agnostic).

Set `FALKOR_HOST` / `FALKOR_PORT` in `.env` to point at a different FalkorDB
instance (defaults 127.0.0.1:6379).

## Add a New Page Object

Create a focused class in `src/ui/pages/`.

```typescript
import type { Locator, Page } from '@playwright/test';

export class ProjectsPage {
  private readonly createButton: Locator;

  constructor(private readonly page: Page) {
    this.createButton = page.getByRole('button', { name: /create/i });
  }

  async goto(): Promise<void> {
    await this.page.goto('/projects');
  }

  async createProject(): Promise<void> {
    await this.createButton.click();
  }
}
```

Then expose it from `tests/fixtures/TestFixtures.ts` when many tests need it.

## Add a New API Service

Create a service in `src/api/services/`.

```typescript
import type { APIResponse } from '@playwright/test';
import { BaseApiClient } from '../clients/BaseApiClient';

export class UserService extends BaseApiClient {
  async getUser(userId: string): Promise<APIResponse> {
    return this.get(`/users/${userId}`);
  }
}
```

Add typed request/response models under `src/api/models/` and payload factories under `src/data/factories/` when needed.

## Add a New Test

Web example:

```typescript
import { expect, test } from '../../fixtures/TestFixtures';

test('loads the home page', async ({ homePage }) => {
  await homePage.goto();

  await expect(homePage.getMainContent()).toBeVisible();
});
```

API example:

```typescript
import { expect, test } from '../../fixtures/TestFixtures';

test('health endpoint is available', async ({ healthService }) => {
  const response = await healthService.getHealth();

  expect(response.ok()).toBeTruthy();
});
```

## Add a New Environment

1. Create `.env.<name>`, for example `.env.qa`.
2. Set `BASE_URL`, `API_BASE_URL`, and any credentials/tokens.
3. Run with `ENV=<name>`.
4. Keep secrets outside git and inject them in CI/CD.

## Reporting

Playwright is configured with these reporters:

- console list
- HTML report in `./test-reports/unmanaged/playwright-report/`
- Allure results in `./test-reports/unmanaged/allure-results/` (`allure-playwright` 3.13.0; Jira links use `HARBORRAG_V2_JIRA_URL`)
- Allure HTML via `npm run allure:generate` into `./test-reports/unmanaged/allure-report/` (`allure-commandline` 2.46.1, requires Java)
- Playwright raw output in `./test-reports/unmanaged/playwright-output/`
- screenshots on failure
- video on failure
- traces retained on failure
- retries enabled in CI

Reports should not include environment secrets. Avoid logging passwords, tokens, client secrets, or authorization headers.

## CI/CD

Recommended CI sequence:

```bash
npm ci
npx playwright install --with-deps
npm run typecheck
npm run lint
npm test
```

Provide `BASE_URL`, `API_BASE_URL`, `USERNAME`, `PASSWORD`, `ADMIN_API_TOKEN`, and `READER_API_TOKEN` using CI secret management.
