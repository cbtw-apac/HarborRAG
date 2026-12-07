import type { APIRequestContext } from '@playwright/test';
import { config } from '../../config/env';
import { AtlassianClient } from './AtlassianClient';

/** Atlassian Document Format body, as the Jira REST v3 API stores descriptions and comments. */
export type AdfDocument = { type: 'doc'; version: 1; content: unknown[] };

/** An ADF document with one paragraph per line of text. */
export function adfFromText(text: string): AdfDocument {
  return {
    type: 'doc',
    version: 1,
    content: text.split('\n').map((line) => ({ type: 'paragraph', content: line === '' ? [] : [{ type: 'text', text: line }] }))
  };
}

export type NewIssue = {
  projectKey: string;
  /** Issue type name, e.g. Improvement. */
  issueType: string;
  summary: string;
  description: string;
  labels: string[];
  /** Jira accountId of the assignee. Optional: when omitted the issue is left unassigned. */
  assigneeAccountId?: string;
};

/**
 * Writes the test data of the E2E-FLOW-JIRA-02 spec: edits a description, adds and deletes a comment, and creates
 * a new issue. Every call names one issue key or one project; the spec decides which issues it may touch.
 */
export class JiraWriter {
  private readonly client: AtlassianClient;
  private readonly baseUrl: string;

  constructor(request: APIRequestContext, baseUrl: string = config.atlassian.jiraUrl) {
    this.client = new AtlassianClient(request);
    this.baseUrl = baseUrl.replace(/\/$/, '');
  }

  /** Replaces the description of one issue. `description` is an ADF document (or null to clear it). */
  async setDescription(key: string, description: AdfDocument | null): Promise<void> {
    const response = await this.client.put(`${this.baseUrl}/rest/api/3/issue/${encodeURIComponent(key)}`, { fields: { description } });
    if (!response.ok()) throw new Error(`set description of ${key} failed with HTTP ${response.status()}`);
  }

  /** Adds a comment to one issue and returns the comment id. */
  async addComment(key: string, text: string): Promise<string> {
    const response = await this.client.post(`${this.baseUrl}/rest/api/3/issue/${encodeURIComponent(key)}/comment`, {
      body: adfFromText(text)
    });
    const comment = await this.client.json<{ id: string }>(response, `add comment to ${key}`);
    return comment.id;
  }

  /** Deletes one comment of one issue. */
  async deleteComment(key: string, commentId: string): Promise<void> {
    const response = await this.client.delete(`${this.baseUrl}/rest/api/3/issue/${encodeURIComponent(key)}/comment/${commentId}`);
    if (!response.ok()) throw new Error(`delete comment ${commentId} of ${key} failed with HTTP ${response.status()}`);
  }

  /** Creates an issue and returns its key. */
  async createIssue(input: NewIssue): Promise<string> {
    const fields: Record<string, unknown> = {
      project: { key: input.projectKey },
      issuetype: { name: input.issueType },
      summary: input.summary,
      description: adfFromText(input.description),
      labels: input.labels
    };
    if (input.assigneeAccountId) fields.assignee = { accountId: input.assigneeAccountId };
    const response = await this.client.post(`${this.baseUrl}/rest/api/3/issue`, { fields });
    const created = await this.client.json<{ key: string }>(response, `create issue in ${input.projectKey}`);
    return created.key;
  }
}
