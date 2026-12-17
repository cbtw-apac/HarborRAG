// HARBORRAG-1375 (E2E-FLOW-LOCAL-06): docs only. The Local connector is set up, ingested and searched with the commands
// the documentation gives, run as written, and nothing taken from outside the docs.
//
// Test case for readers: docs/local/HARBORRAG-1375-e2e-local-docs-only.md (step table, data, deviations, manual checklist).
//
// Automated part (handoff decision 3): the YAML and the `uv run harborrag ...` commands are the ones the docs show. Step 1
// checks they are still in the docs, so a changed doc fails the test. Finding the section on the website and following it
// without outside help stay manual (the doc, section 4).
//
// One connection, one run, one run id. Steps share the run state and run in order; a step that needs an earlier result
// skips itself when that step did not produce it. Destructive: no (services are not stopped).
//
// Environment (names only; values stay in .env): HARBORRAG_E2E_LOCAL_ROOT, HARBORRAG_E2E_LOCAL_ROOT_IN_WORKER,
// HARBORRAG_MCP_URL, HARBORRAG_E2E_MCP_TOKEN, QDRANT_URL, HARBORRAG_E2E_KEEP_DATA (optional). The CLI reads its own settings
// from the repository's env/ folder. When CI is set, a missing setting fails the run instead of skipping.

import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { test, expect, request as playwrightRequest, type APIRequestContext } from '@playwright/test';
import { cleanupProject, ensureProject, getIngestion } from '../../../../../src/api/services/IngestionRunner';
import { config } from '../../../../../src/config/env';
import { createRunContext, requireStored } from '../../../../../src/e2e/RunContext';
import { skipIfEnvMissing } from '../../../../../src/fixtures/EnvGuard';
import { graphDataReader } from '../../../../../src/services/falkor/GraphDataReader';
import { hitPaths, scopeIdOf } from '../../../../../src/services/local/LocalChecks';
import { loadManifest, LocalSource } from '../../../../../src/services/local/LocalSource';
import { McpClient } from '../../../../../src/services/mcp/McpClient';
import { listSources } from '../../../../../src/services/mcp/McpReaders';
import { searchHits } from '../../../../../src/services/mcp/McpVectorSearch';

// ---- Documented commands and text (copied from the docs; step 1 checks they are still there) ----

/** The repository root. The commands run from it; the spec runs from project/harborrag_automation_testing, two levels below. */
const REPO_ROOT = path.resolve(process.cwd(), '..', '..');

const DOC_FILES = {
  connections: 'docs/users/connections.md',
  cli: 'docs/users/cli-reference/README.md',
  quickStart: 'docs/getting-started/quick-start.md'
} as const;

/** Text the docs must still contain, one line each: the section, the YAML template and the commands used below. */
const DOCUMENTED_TEXT: Array<{ doc: keyof typeof DOC_FILES; text: string }> = [
  { doc: 'connections', text: '## Local files' },
  { doc: 'cli', text: 'source_type: local_file' },
  { doc: 'cli', text: 'uv run harborrag connections create engineering/jira-main -f jira-main.yaml' },
  { doc: 'quickStart', text: 'uv run harborrag ingestions start default/harborrag-workspace --wait' },
  { doc: 'cli', text: 'uv run harborrag ingestions get INGESTION_ID --watch' }
];

const FIXTURE = '01_supported_formats'; // the 15 supported files, as in the ticket
const KEYWORD = loadManifest().formats['notes_txt.txt']; // "LOC-TXT-KEY-3C4D5E", the query of the ticket
const VALID_FILE = 'notes_txt.txt';
const MCP_ENV = ['HARBORRAG_MCP_URL', 'HARBORRAG_E2E_MCP_TOKEN'];
const RUN_LIMIT_MS = 10 * 60_000;
// cleanupProject waits up to 300 s for the project to delete; the afterAll hook must outlast that, or the default 30 s kills it.
const CLEANUP_LIMIT_MS = 330_000;
const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;

type State = {
  runId: string;
  tenant: string;
  project: string;
  connection: string;
  /** Set when `connections create` exits 0. */
  connected?: boolean;
  /** The run of step 3, from the output of `ingestions start --wait`. */
  ingestionId?: string;
  graph?: string;
  scope?: string;
};

const { state, save } = createRunContext<State>('e2e-local-1375', (runId) => ({
  runId,
  tenant: config.local.sharedTenant,
  project: `e2e-local-f06-${runId}`,
  connection: `f06-local-${runId}`
}));

const source = new LocalSource(state.runId);

/** The connection ref, PROJECT_ID/CONNECTION_ID, as the documented commands take it. */
const ref = () => `${state.project}/${state.connection}`;

// ---- Helpers ----

type CliResult = { status: number | null; output: string };

/**
 * Runs `uv run harborrag <args>` from the repository root, as the docs show. The tenant goes in HARBORRAG_TENANT_ID, the
 * environment variable the CLI reference documents for it, so the commands stay as written. Output is stdout + stderr
 * without colour codes.
 */
function harborrag(args: string[]): CliResult {
  const result = spawnSync('uv', ['run', 'harborrag', ...args], {
    cwd: REPO_ROOT,
    encoding: 'utf8',
    timeout: RUN_LIMIT_MS,
    windowsHide: true,
    env: { ...process.env, PYTHONIOENCODING: 'utf-8', HARBORRAG_TENANT_ID: state.tenant }
  });
  // eslint-disable-next-line no-control-regex -- strip ANSI colour codes from the CLI output
  const output = `${result.stdout ?? ''}${result.stderr ?? ''}${result.error ? String(result.error) : ''}`.replace(/\x1b\[[0-9;]*m/g, '');
  return { status: result.status, output };
}

/** The last lines of a CLI output, for a failure message. Connection bodies of Local files hold no secrets. */
const tail = (output: string) => output.trim().split('\n').slice(-12).join('\n');

/** The JSON object in a CLI output (the output may carry a banner before it). */
function jsonOf<T>(output: string): T {
  return JSON.parse(output.slice(output.indexOf('{'), output.lastIndexOf('}') + 1)) as T;
}

async function graphName(): Promise<string> {
  if (!state.graph) {
    state.graph = requireStored(await graphDataReader.resolveGraphNameForTenant(state.tenant), `no FalkorDB graph for tenant ${state.tenant}`);
    save();
  }
  return state.graph;
}

/** source_scope_id of the connection; throws while the graph has no DataSource for it. */
async function scope(): Promise<string> {
  if (!state.scope) {
    state.scope = await scopeIdOf(await graphName(), ref());
    save();
  }
  return state.scope;
}

function needConnection(): void {
  test.skip(!state.connected, 'step 2 must create the connection first');
}

function needRun(): string {
  test.skip(!state.ingestionId, 'step 3 must start the run first');
  return state.ingestionId as string;
}

// ---- Spec ----

test.describe('HARBORRAG-1375 Local set up from the docs only E2E', { tag: ['@HARBORRAG-1375', '@e2e', '@local'] }, () => {
  test.describe.configure({ timeout: RUN_LIMIT_MS + 5 * 60_000 });

  let mcpContext: APIRequestContext | undefined;
  let mcp: McpClient | undefined;

  /** The MCP client, opened on first use so a missing or wrong MCP setting fails only the MCP steps. */
  async function mcpClient(): Promise<McpClient> {
    if (!mcp) {
      mcpContext = await playwrightRequest.newContext();
      const client = new McpClient(mcpContext, config.mcp.url, config.local.mcpToken);
      await client.initialize();
      mcp = client;
    }
    return mcp;
  }

  test.beforeAll(() => {
    skipIfEnvMissing('HARBORRAG_E2E_LOCAL_ROOT', 'HARBORRAG_E2E_LOCAL_ROOT_IN_WORKER');
  });

  // Playwright starts a new worker after a failed test and runs afterAll in the old one. Cleaning up then would delete
  // the project the later steps still need, so a worker that saw a failure leaves the data in place (the last worker
  // of the run, if all its steps pass, removes it).
  let failedInThisWorker = false;
  // eslint-disable-next-line no-empty-pattern -- Playwright requires the destructuring pattern for the fixtures argument
  test.afterEach(({}, testInfo) => {
    if (testInfo.status !== testInfo.expectedStatus) failedInThisWorker = true;
  });

  test.afterAll(async () => {
    test.setTimeout(CLEANUP_LIMIT_MS);
    if (mcpContext) await mcpContext.dispose();
    if (config.local.keepData) return;
    if (failedInThisWorker) {
      test.info().annotations.push({ type: 'cleanup', description: `a step failed: project ${state.project} and ${source.runDir} are kept` });
      return;
    }
    const context = await playwrightRequest.newContext({ baseURL: config.apiBaseUrl });
    try {
      const summary = await cleanupProject(context, state.tenant, state.project);
      if (!summary.deleted) test.info().annotations.push({ type: 'cleanup', description: `project not removed: ${JSON.stringify(summary)}` });
    } finally {
      await context.dispose();
      source.remove();
    }
  });

  test('Step 1 The YAML and the commands of this flow are in the documentation', { tag: '@step-1' }, async () => {
    for (const { doc, text } of DOCUMENTED_TEXT) {
      const file = path.join(REPO_ROOT, DOC_FILES[doc]);
      if (!fs.existsSync(file)) throw new Error(`documentation file not found: ${file}`);
      expect.soft(fs.readFileSync(file, 'utf8'), `${DOC_FILES[doc]} still has: ${text}`).toContain(text);
    }
  });

  test('Step 2 Configure the Local connector: the YAML of the docs, then connections create', { tag: '@step-2' }, async ({ request }) => {
    const dir = source.stage(FIXTURE);
    await ensureProject(request, state.tenant, state.project, `qa-e2e F06 local ${state.runId}`);

    // The docs' local_file template, with the connection name and the worker path of the staged fixture.
    const yamlDir = path.resolve('test-results', `e2e-local-1375-${state.runId}`);
    fs.mkdirSync(yamlDir, { recursive: true });
    const body = path.join(yamlDir, 'connection.yaml');
    fs.writeFileSync(
      body,
      [
        'source_type: local_file',
        `name: F06 local docs ${state.runId}`,
        'credentials: {}',
        'config:',
        `  source_path: ${JSON.stringify(source.workerPath(dir))}`,
        ''
      ].join('\n')
    );

    const created = harborrag(['connections', 'create', ref(), '-f', body]);
    expect(created.status, `connections create exits 0:\n${tail(created.output)}`).toBe(0);
    state.connected = true;
    save();

    const shown = harborrag(['connections', 'get', ref(), '-o', 'json']);
    expect(shown.status, `connections get exits 0:\n${tail(shown.output)}`).toBe(0);
    const connection = jsonOf<{ source_type?: string; config?: { source_path?: string } }>(shown.output);
    expect.soft(connection.source_type, 'the connection is a local_file connection').toBe('local_file');
    expect.soft(connection.config?.source_path, 'the connection points at the staged fixture').toBe(source.workerPath(dir));
  });

  test('Step 3 Start the ingestion with the documented command and follow it with --wait', { tag: '@step-3' }, async () => {
    needConnection();
    const started = harborrag(['ingestions', 'start', ref(), '--wait']);
    const id = started.output.match(UUID)?.[0];
    state.ingestionId = id;
    save();
    expect(started.status, `ingestions start --wait exits 0 (8 = the run failed or was cancelled):\n${tail(started.output)}`).toBe(0);
    expect(id, `the output names the run id:\n${tail(started.output)}`).toBeTruthy();
  });

  test('Step 4 Check the state with the documented command: the run ends SUCCESS', { tag: '@step-4' }, async ({ request }) => {
    const ingestionId = needRun();
    // `ingestions get --watch` exits 8 unless the run succeeds, so 0 is the documented "succeeded".
    const checked = harborrag(['ingestions', 'get', ingestionId, '--watch']);
    expect(checked.status, `ingestions get --watch exits 0:\n${tail(checked.output)}`).toBe(0);
    const detail = await getIngestion(request, state.tenant, ingestionId);
    expect(detail.status, 'the API agrees: the run is succeeded').toBe('succeeded');
  });

  test('Step 5 Retrieval: vector_search finds notes_txt.txt and list_sources shows a local source', { tag: '@step-5' }, async () => {
    skipIfEnvMissing(...MCP_ENV);
    needRun();
    const scopeId = await scope();
    // Qdrant is written just after the run reports succeeded, so poll.
    await expect
      .poll(async () => hitPaths(await searchHits(await mcpClient(), state.tenant, KEYWORD, 20, { source_scope_id: scopeId }), KEYWORD), {
        message: `${KEYWORD} returns ${VALID_FILE}`,
        timeout: 30_000
      })
      .toContain(VALID_FILE);

    const { sources } = await listSources(await mcpClient(), state.tenant);
    const types = sources.map((item) => item.connector_type);
    expect(types.some((type) => /local/i.test(type)), `list_sources shows a local source, found: ${types.join(', ')}`).toBe(true);
  });
});
