import type { APIRequestContext } from '@playwright/test';
import { call, uniqueId } from '../clients/V2ApiClient';
import { config, missingEnv } from '../../config/env';
import { jiraConnectionBody } from '../../services/atlassian/JiraConnection';
import { JiraService } from '../../services/atlassian/JiraService';
import { searchKeysByLabel } from '../../services/atlassian/JiraRunData';
import { sleep } from '../../utils/sleep';
import {
  ensureConnection,
  ensureProject,
  getIngestion,
  startIngestion,
  tenantAdminCall,
  TERMINAL_INGESTION_STATUSES
} from './IngestionRunner';

/** The Jira settings the content ingestion needs. Without them the project is created but stays empty. */
export const CHAT_PROJECT_JIRA_ENV = [
  'HARBORRAG_V2_JIRA_URL',
  'HARBORRAG_V2_ATLASSIAN_EMAIL',
  'HARBORRAG_V2_ATLASSIAN_API_TOKEN',
  'HARBORRAG_V2_JIRA_PROJECT_KEY'
];

/** Label of the seeded Jira issues (fixture data of HARBORRAG-1352), reused as indexable content. */
const SEED_LABEL = 'auto-e2e-jira-harborrag-1352';
const CONNECTION_ID = 'jira-chat-1435';
const MAX_ISSUES = 10;

export type ChatProject = {
  projectId: string;
  /** True when an ingestion of the project succeeded, so completions can be answered. */
  indexed: boolean;
  /** Why the project has no content (missing settings, ingestion status), or undefined when indexed. */
  note?: string;
};

/**
 * Creates a project of its own for a chat suite and fills it with content: upserts the project, adds a Jira
 * connection limited to the seeded issues (attachments off, so it stays quick), starts an ingestion and waits
 * until it is terminal. Uses the default tenant (no X-Tenant-Id), the same one the reader calls use.
 * Never throws for a missing Jira setting or a failed ingestion: it returns `indexed: false` and the reason,
 * so the caller decides whether to skip or fail.
 */
export async function createChatProject(
  request: APIRequestContext,
  options: { prefix?: string; ingestionLimitMs?: number } = {}
): Promise<ChatProject> {
  const projectId = uniqueId(options.prefix ?? 'chat');
  await ensureProject(request, undefined, projectId, `Chat suite ${projectId}`);

  const missing = missingEnv(...CHAT_PROJECT_JIRA_ENV);
  if (missing.length > 0) {
    return { projectId, indexed: false, note: `${missing.join(', ')} not set; the project was created empty` };
  }

  const jiraProject = config.atlassian.jiraProjectKey!;
  const jira = new JiraService(request, config.atlassian.jiraUrl);
  const issueKeys = (await searchKeysByLabel(jira, jiraProject, SEED_LABEL)).slice(0, MAX_ISSUES);
  if (issueKeys.length === 0) {
    return { projectId, indexed: false, note: `no Jira issue with label ${SEED_LABEL} in ${jiraProject}` };
  }

  const body = jiraConnectionBody({
    name: CONNECTION_ID,
    baseUrl: config.atlassian.jiraUrl,
    email: config.atlassian.email!,
    apiToken: config.atlassian.apiToken!,
    projectKey: jiraProject,
    issueKeys
  });
  body.config.include_attachments = false;
  await ensureConnection(request, undefined, projectId, CONNECTION_ID, body);

  const run = await startIngestion(request, undefined, projectId, CONNECTION_ID);
  const deadline = Date.now() + (options.ingestionLimitMs ?? 10 * 60_000);
  let status = run.status;
  while (!TERMINAL_INGESTION_STATUSES.includes(status) && Date.now() < deadline) {
    await sleep(2_000);
    status = (await getIngestion(request, undefined, run.ingestion_id)).status;
  }
  return status === 'succeeded'
    ? { projectId, indexed: true }
    : { projectId, indexed: false, note: `ingestion ${run.ingestion_id} ended as "${status}"` };
}

/** Deletes a project made by createChatProject. Best effort: a failed cleanup must not fail the suite. */
export async function deleteChatProject(request: APIRequestContext, projectId: string): Promise<void> {
  // cascade=true: without it the server answers 409 in_use for a project that still has its connection.
  await call(request, 'DELETE', `/v1/admin/projects/${projectId}?cascade=true`, { caller: 'admin' }).catch(() => undefined);
}

export type ForeignProject = { tenant: string; projectId: string };

/**
 * Creates a project in a tenant of its own, so a reader of the default tenant has no access to it. A tenant exists
 * as soon as a call carries its X-Tenant-Id, so no setting is needed.
 */
export async function createForeignProject(request: APIRequestContext, prefix = 'chat-foreign'): Promise<ForeignProject> {
  const projectId = uniqueId(prefix);
  const tenant = `e2e_${projectId.replace(/-/g, '_')}`;
  await ensureProject(request, tenant, projectId, `Foreign project ${projectId}`);
  return { tenant, projectId };
}

/** Deletes a project made by createForeignProject. Best effort. */
export async function deleteForeignProject(request: APIRequestContext, foreign: ForeignProject): Promise<void> {
  await tenantAdminCall(request, foreign.tenant, 'DELETE', `/v1/admin/projects/${foreign.projectId}?cascade=true`).catch(() => undefined);
}
