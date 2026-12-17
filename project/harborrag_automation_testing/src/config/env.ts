import dotenv from 'dotenv';
import path from 'path';

export type TestEnvironment = 'dev' | 'qa' | 'staging' | string;

const selectedEnv = process.env.ENV ?? 'dev';

dotenv.config({
  path: path.resolve(process.cwd(), `.env.${selectedEnv}`),
  override: true
});
dotenv.config({
  path: path.resolve(process.cwd(), '.env'),
  override: false
});

function required(name: string): string {
  const value = process.env[name];

  if (!value) {
    throw new Error(`Required environment variable ${name} is missing.`);
  }

  return value;
}

/** The names, from the ones given, that are not set (or are empty) in the environment. */
export function missingEnv(...names: string[]): string[] {
  return names.filter((name) => !process.env[name]);
}

function optional(name: string): string | undefined {
  const value = process.env[name];

  return value === undefined || value === '' ? undefined : value;
}

function booleanFromEnv(name: string, defaultValue: boolean): boolean {
  const value = process.env[name];

  if (value === undefined) {
    return defaultValue;
  }

  return value.toLowerCase() === 'true';
}

function numberFromEnv(name: string, defaultValue: number): number {
  const value = process.env[name];

  if (!value) {
    return defaultValue;
  }

  const parsed = Number(value);

  return Number.isFinite(parsed) ? parsed : defaultValue;
}

export const config = {
  env: selectedEnv as TestEnvironment,
  // On CI a missing setting fails the run instead of skipping the test (see skipIfEnvMissing).
  isCI: Boolean(process.env.CI),
  // Web UI address. Only the `web` project needs it, so API-only runs work without it.
  baseUrl: optional('BASE_URL'),
  apiBaseUrl: required('API_BASE_URL'),
  username: optional('USERNAME'),
  password: optional('PASSWORD'),
  adminApiToken: optional('ADMIN_API_TOKEN'),
  editorApiToken: optional('EDITOR_API_TOKEN'),
  readerApiToken: optional('READER_API_TOKEN'),
  adminExpiredApiToken: optional('ADMIN_EXPIRED_API_TOKEN'),
  readerExpiredApiToken: optional('READER_EXPIRED_API_TOKEN'),
  headless: booleanFromEnv('HEADLESS', true),
  schedule: {
    tenant: optional('SCHEDULE_TENANT'),
    connectionId: optional('SCHEDULE_CONNECTION_ID'),
    connectorIds: (process.env.SCHEDULE_CONNECTOR_IDS ?? '')
      .split(',')
      .map((value) => value.trim())
      .filter(Boolean)
  },
  sharepoint: {
    connectionId: optional('SHAREPOINT_CONNECTION_ID'),
    mode: process.env.SHAREPOINT_INGESTION_MODE ?? 'incremental'
  },
  projectsConnections: {
    // A tenant-B admin token, used only to prove cross-tenant project/connection
    // access by ID returns 404 (see HARBORRAG-1347 Q12). Optional: those tests
    // are skipped when it isn't set.
    tenantBAdminApiToken: optional('PROJECTS_TENANT_B_ADMIN_API_TOKEN'),
    // A host already present in the backend's HARBORRAG_CONNECTOR_ALLOWED_HOSTS
    // allowlist, used for the positive SSRF-allowlist case (AC14). Optional:
    // that one test is skipped when it isn't set, since it depends on the
    // backend's own env configuration, not something this test suite controls.
    allowedConnectorHost: optional('PROJECTS_ALLOWED_CONNECTOR_HOST')
  },
  // HARBORRAG-1347..1435 API suites (formerly tests/api/http-v2.0.0/common).
  v2: {
    projectId: optional('HARBORRAG_V2_PROJECT_ID'),
    connectionId: optional('HARBORRAG_V2_CONNECTION_ID'),
    foreignProjectId: optional('HARBORRAG_V2_FOREIGN_PROJECT_ID'),
    foreignTenant: optional('HARBORRAG_V2_FOREIGN_TENANT'),
    opsBaseUrl: optional('HARBORRAG_OPS_BASE_URL'),
    scrapeToken: optional('HARBORRAG_METRICS_SCRAPE_TOKEN'),
    otherReaderApiToken: optional('HARBORRAG_V2_OTHER_READER_API_TOKEN'),
    // Stops and restarts backend dependencies (HARBORRAG-1348 outage checks). Off unless set to true.
    // The stop/start shell commands are read per dependency from HARBORRAG_CONTROL_<DEP>_STOP / _START.
    destructiveEnabled: booleanFromEnv('HARBORRAG_DESTRUCTIVE_TESTS', false)
  },
  // Real Atlassian site used by connections created in the v2 suites. Read from .env; never hard-coded secrets.
  atlassian: {
    // No default: the URL must be set in .env. Read when a test uses it, so runs that never touch Atlassian do not need it.
    get jiraUrl(): string {
      return required('HARBORRAG_V2_JIRA_URL');
    },
    get confluenceUrl(): string {
      return required('HARBORRAG_V2_CONFLUENCE_URL');
    },
    email: optional('HARBORRAG_V2_ATLASSIAN_EMAIL'),
    apiToken: optional('HARBORRAG_V2_ATLASSIAN_API_TOKEN'),
    /** A token revoked in Atlassian: run D of HARBORRAG-1368 (step 1). */
    revokedApiToken: optional('HARBORRAG_E2E_CONF_REVOKED_TOKEN'),
    /** A Jira token revoked in Atlassian: run D of HARBORRAG-1355 (step 1). */
    jiraRevokedApiToken: optional('HARBORRAG_E2E_JIRA_REVOKED_TOKEN'),
    jiraProjectKey: optional('HARBORRAG_V2_JIRA_PROJECT_KEY'),
    confluenceSpaceKey: optional('HARBORRAG_V2_CONFLUENCE_SPACE_KEY')
  },
  // The address, namespace and UI URL have no default: they must be set in .env. They are checked when a test reads
  // them, so a run that never uses Temporal (for example the HTTP foundation suite) does not need them.
  temporal: {
    // gRPC frontend (7233). The SDK never talks to the Web UI on 8080.
    get address(): string {
      return required('HARBORRAG_TEMPORAL_TARGET');
    },
    get namespace(): string {
      return required('HARBORRAG_TEMPORAL_NAMESPACE');
    },
    // Only set for Temporal Cloud; a non-empty key switches the connection to TLS.
    apiKey: optional('HARBORRAG_TEMPORAL_API_KEY'),
    // Web UI base URL: the UI HTTP API used by the Jira E2E specs, and links to workflow pages.
    get uiUrl(): string {
      return required('TEMPORAL_UI_URL');
    }
  },
  // Local-files connection used by the local ingestion specs. No default: it must be set in .env.
  localIngestion: {
    get connectionId(): string {
      return required('LOCAL_INGESTION_CONNECTION_ID');
    }
  },
  // Settings of the Local E2E specs (HARBORRAG-1370..1375). Local files are written on the host and read by the API
  // and the worker through a bind mount: hostRoot is the host folder, workerRoot the same folder inside the containers.
  local: {
    get hostRoot(): string {
      return required('HARBORRAG_E2E_LOCAL_ROOT');
    },
    get workerRoot(): string {
      return required('HARBORRAG_E2E_LOCAL_ROOT_IN_WORKER');
    },
    // Tenant every Local run uses. MCP reads Local files only in the tenant it treats as shared
    // (HARBORRAG_CORPUS_SHARED_TENANT_ID in env/.env.mcp), because local files carry no ACL.
    sharedTenant: process.env.HARBORRAG_E2E_SHARED_TENANT || 'e2e_shared',
    // Bearer token the Local E2E specs send to the MCP server. It must read the shared tenant (an owner token).
    // Not the Jira reader key: that one is bound to a single tenant.
    mcpToken: process.env.HARBORRAG_E2E_MCP_TOKEN ?? '',
    // Leave the project, its data and the copied files in place after the run (for debugging).
    keepData: booleanFromEnv('HARBORRAG_E2E_KEEP_DATA', false)
  },
  // Settings of the Jira E2E specs.
  e2e: {
    // Jira accountId of the assignee of the issue that HARBORRAG-1353 step 7 creates. Optional: unset means no assignee is set.
    jiraAssigneeAccountId: optional('HARBORRAG_E2E_JIRA_ASSIGNEE_ACCOUNT_ID')
  },
  // MCP server used by the Jira E2E specs. The URL has no default and is checked when a test reads it. The reader
  // key is optional: the MCP checks are skipped without it (and fail on CI). It is bound to one tenant, so it must
  // belong to the tenant the run creates.
  mcp: {
    get url(): string {
      return required('HARBORRAG_MCP_URL');
    },
    readerKey: optional('HARBORRAG_MCP_READER_KEY')
  },
  // HarborRAG control database (PostgreSQL 15, deploy/compose/docker-compose.database.yml).
  // Same POSTGRES_* names as the compose files; set them in .env. Nothing is read unless a test uses PostgresService.
  postgres: {
    host: process.env.POSTGRES_HOST ?? '127.0.0.1',
    port: numberFromEnv('POSTGRES_PORT', 5432),
    user: optional('POSTGRES_USER'),
    password: optional('POSTGRES_PASSWORD'),
    database: process.env.POSTGRES_DB ?? 'harborrag',
    // On by default: the server rejects writes from test connections (see PostgresService).
    readOnly: booleanFromEnv('POSTGRES_TEST_READ_ONLY', true),
    poolMax: numberFromEnv('POSTGRES_POOL_MAX', 2)
  },
  falkor: {
    host: process.env.FALKOR_HOST ?? '127.0.0.1',
    port: numberFromEnv('FALKOR_PORT', 6379),
    username: optional('FALKOR_USERNAME'),
    password: optional('FALKOR_PASSWORD'),
    tenantGraphPrefix: process.env.FALKOR_TENANT_GRAPH_PREFIX ?? 'harborrag_tenant'
  },
  qdrant: {
    enabled: booleanFromEnv('QDRANT_ENABLED', false),
    // No default: QDRANT_URL must be set in .env. Checked when a test reads it.
    get url(): string {
      return required('QDRANT_URL');
    },
    apiKey: optional('QDRANT_API_KEY'),
    collection: process.env.QDRANT_COLLECTION ?? '',
    dataCheckSharePointCollection: optional('DATA_CHECK_SHAREPOINT_QDRANT_COLLECTION'),
    timeoutMs: numberFromEnv('QDRANT_TIMEOUT_MS', 30_000)
  }
} as const;
