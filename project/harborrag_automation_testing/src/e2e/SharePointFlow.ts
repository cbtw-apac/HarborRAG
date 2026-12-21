// Shared helpers for the SharePoint E2E flows (HARBORRAG-1358 to 1362). Each flow owns one connection id and runs its
// ingestions in one tenant. Keyword checks only look at the documents of the run they check, because the tenant is
// shared by all runs.

import { expect, type APIRequestContext } from '@playwright/test';
import { call } from '../api/clients/V2ApiClient';
import {
  ensureConnection,
  ensureProject,
  getIngestion,
  startIngestion,
  temporalStatus,
  type IngestionDetail,
  type IngestionObservation
} from '../api/services/IngestionRunner';
import { listAllIngestionDocuments } from '../api/services/IngestionDocuments';
import { mentioning, searchHits } from '../services/mcp/McpVectorSearch';
import type { McpClient } from '../services/mcp/McpClient';

/** The tenant every SharePoint flow uses. It is not empty: runs are told apart by their own document ids. */
export const SHAREPOINT_TENANT = 'DEFAULT';
/** The tenant of the SharePoint flows for now: SHAREPOINT_TENANT_1358 (the 1358 tenant), else DEFAULT. Cleared before a run. */
export const sharePointTenant = (): string => process.env.SHAREPOINT_TENANT_1358?.trim() || SHAREPOINT_TENANT;
/** Document library of the test site. Assumed to be the default library ("Documents"). */
export const SHAREPOINT_DRIVE = 'Documents';
/** Test data folder in the SharePoint library (the folder that holds the scopes of every flow). */
export const SHAREPOINT_DATA = 'Testing - SharePoint Connector/harborrag-sharepoint-test';

export const SP_ALLOWED_EXTENSIONS = [
  'html', 'odt', 'doc', 'md', 'markdown', 'txt', 'docx', 'pptx', 'xlsx', 'csv', 'epub', 'pdf', 'png', 'jpg', 'jpeg'
];

export const TOP_K = 20;

export type SharePointRun = { ingestionId: string; status: string; tenant: string; project: string };

export function sharePointEnv() {
  const siteUrl = process.env.SHAREPOINT_SITE_URL ?? '';
  const tenantId = process.env.MICROSOFT_TENANT_ID ?? '';
  const clientId = process.env.MICROSOFT_CLIENT_ID ?? '';
  return { siteUrl, tenantId, clientId, configured: Boolean(siteUrl && tenantId && clientId) };
}

/** Connection body: device_code sign-in (API method "oauth"), one library and root folder, the allowed file types. */
export function sharePointConnectionBody(options: {
  connectionId: string;
  rootPath?: string;
  site?: string;
  includePages?: boolean;
  allowedExtensions?: string[];
  clientId?: string;
}) {
  const env = sharePointEnv();
  return {
    source_type: 'sharepoint',
    name: options.connectionId,
    // The API names the device-code sign-in method "oauth" (SharePointDelegatedCredentials); there is no client secret.
    credentials: {
      method: 'oauth',
      tenant_id: env.tenantId,
      client_id: options.clientId ?? env.clientId,
      graph_api_url: 'https://graph.microsoft.com/v1.0'
    },
    config: {
      site_url: options.site ?? env.siteUrl,
      drive_name: SHAREPOINT_DRIVE,
      ...(options.rootPath ? { root_path: options.rootPath } : {}),
      crawl_all_drives: false,
      recursive: true,
      allowed_extensions: options.allowedExtensions ?? SP_ALLOWED_EXTENSIONS,
      excluded_extensions: [],
      include_hidden: false,
      include_pages: options.includePages ?? false,
      max_file_size_bytes: 20971520,
      fail_on_error: false
    },
    advanced: {}
  };
}

/** Creates the project and connection of a run and starts its ingestion. Returns the run without waiting for it. */
/**
 * Deletes one project of a tenant with its connections and data (cascade). The API accepts the delete and runs it in
 * the background, so this returns once the request is accepted; a missing project is not an error.
 */
export async function deleteSharePointProject(request: APIRequestContext, tenant: string, project: string): Promise<number> {
  const response = await call(request, 'DELETE', `/v1/admin/projects/${project}`, {
    caller: 'admin',
    headers: { 'X-Tenant-Id': tenant },
    query: { cascade: 'true' }
  });
  return response.status();
}

export async function startSharePointRun(
  request: APIRequestContext,
  options: {
    connectionId: string;
    scope: string;
    runId: string;
    rootPath?: string;
    site?: string;
    includePages?: boolean;
    allowedExtensions?: string[];
    mode?: 'incremental' | 'force';
    clientId?: string;
    tenant?: string;
    /** Project to run in. Runs that must share state (incremental after full) use the same project. */
    project?: string;
  }
): Promise<SharePointRun> {
  const tenant = options.tenant ?? SHAREPOINT_TENANT;
  const project = options.project ?? `e2e-sp-${options.connectionId.replace(/^sharepoint-main-/, '')}-${options.scope}-${options.runId}`;
  await ensureProject(request, tenant, project, `E2E SharePoint ${options.connectionId} ${options.scope} ${options.runId}`);
  await ensureConnection(request, tenant, project, options.connectionId, sharePointConnectionBody(options));
  const run = await startIngestion(request, tenant, project, options.connectionId, options.mode ?? 'incremental');
  return { ingestionId: run.ingestion_id, status: run.status, tenant, project };
}

/** Polls the API until the run has one of the statuses, or the limit passes. Returns the last detail. */
export async function waitForRunStatus(
  request: APIRequestContext,
  run: SharePointRun,
  statuses: string[],
  limitMs: number,
  intervalMs = 2_000
): Promise<IngestionDetail> {
  const deadline = Date.now() + limitMs;
  let detail = await getIngestion(request, run.tenant, run.ingestionId);
  while (!statuses.includes(detail.status) && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
    detail = await getIngestion(request, run.tenant, run.ingestionId);
  }
  return detail;
}

/**
 * Polls the API like waitForRunStatus, and at each read also reads the Temporal status of the run. Returns the API
 * statuses in the order they were seen and every (API, Temporal) pair, so the caller can check them one by one.
 */
export async function waitForRunObserved(
  request: APIRequestContext,
  run: SharePointRun,
  statuses: string[],
  limitMs: number,
  intervalMs = 2_000,
  seedStatus?: string
): Promise<{ detail: IngestionDetail; statusSeen: string[]; observed: IngestionObservation[] }> {
  const deadline = Date.now() + limitMs;
  // seedStatus is the status the start call returned (queued), so the path starts where the run began.
  const statusSeen: string[] = seedStatus ? [seedStatus] : [];
  const observed: IngestionObservation[] = [];
  let detail: IngestionDetail;
  for (;;) {
    detail = await getIngestion(request, run.tenant, run.ingestionId);
    if (statusSeen[statusSeen.length - 1] !== detail.status) statusSeen.push(detail.status);
    observed.push({ api: detail.status, temporal: await temporalStatus(request, run.ingestionId) });
    if (statuses.includes(detail.status) || Date.now() >= deadline) break;
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
  return { detail, statusSeen, observed };
}

/** Document rows of one run (the run's own list, not the tenant's). */
export async function runDocuments(request: APIRequestContext, run: SharePointRun) {
  return listAllIngestionDocuments(request, run.tenant, run.ingestionId);
}

/**
 * Keyword search limited to the documents of one run: the keyword must be found in a chunk of that run's documents.
 * The filter uses metadata.document_id of each hit.
 */
export async function expectFoundInRun(
  mcp: McpClient,
  request: APIRequestContext,
  run: SharePointRun,
  keyword: string,
  found: boolean
): Promise<void> {
  const docIds = new Set((await runDocuments(request, run)).map((doc) => doc.document_id));
  const hits = mentioning(await searchHits(mcp, run.tenant, keyword, TOP_K), keyword).filter((hit) => {
    const metadata = hit.metadata as Record<string, unknown> | undefined;
    return docIds.has(String(metadata?.document_id));
  });
  if (found) expect(hits.length, `"${keyword}" is found in the run`).toBeGreaterThan(0);
  else expect(hits.length, `"${keyword}" is not found in the run`).toBe(0);
}

/**
 * Clears one tenant before a run: cancels its active ingestions, then deletes every project of the tenant with its
 * data (cascade), and waits until no project is left. Returns how many projects were deleted.
 */
export async function clearTenantProjects(request: APIRequestContext, tenant: string): Promise<number> {
  const headers = { 'X-Tenant-Id': tenant };
  const projects = await call(request, 'GET', '/v1/admin/projects', { caller: 'admin', headers, query: { limit: 100 } });
  expect(projects.status()).toBe(200);
  const projectIds = ((await projects.json()) as { items: { project_id: string }[] }).items.map((item) => item.project_id);

  for (const projectId of projectIds) {
    const runs = await call(request, 'GET', '/v1/admin/ingestions', {
      caller: 'admin',
      headers,
      query: { project_id: projectId, limit: 100 }
    });
    expect(runs.status()).toBe(200);
    const active = ((await runs.json()) as { items: { ingestion_id: string; status: string }[] }).items.filter((run) =>
      ['queued', 'running', 'paused'].includes(run.status)
    );
    for (const run of active) {
      await call(request, 'POST', `/v1/admin/ingestions/${run.ingestion_id}/cancel`, { caller: 'admin', headers });
    }
  }

  // A cancelled run takes a moment to stop, and a delete answers 409 until it has: retry for up to 2 minutes.
  for (const projectId of projectIds) {
    for (let attempt = 0; attempt < 24; attempt++) {
      const response = await call(request, 'DELETE', `/v1/admin/projects/${projectId}`, {
        caller: 'admin',
        headers,
        query: { cascade: 'true' }
      });
      if (response.status() < 300) break;
      if (response.status() !== 409) throw new Error(`delete project ${projectId} answered HTTP ${response.status()}`);
      await new Promise((resolve) => setTimeout(resolve, 5_000));
    }
  }

  for (let attempt = 0; attempt < 60; attempt++) {
    const left = await call(request, 'GET', '/v1/admin/projects', { caller: 'admin', headers, query: { limit: 100 } });
    if (((await left.json()) as { items: unknown[] }).items.length === 0) break;
    await new Promise((resolve) => setTimeout(resolve, 5_000));
  }
  return projectIds.length;
}
