import type { APIRequestContext } from '@playwright/test';
import { config } from '../../config/env';
import { AtlassianClient } from './AtlassianClient';

export type JiraIssue = {
  id: string;
  key: string;
  fields: Record<string, unknown>;
};

export type JiraSearchPage = {
  issues: JiraIssue[];
  nextPageToken?: string;
  isLast?: boolean;
};

/** Read-only Jira Cloud REST API v3. Uses the enhanced search endpoint, as the classic /search is deprecated. */
export class JiraService {
  private readonly client: AtlassianClient;
  private readonly baseUrl: string;

  constructor(request: APIRequestContext, baseUrl: string = config.atlassian.jiraUrl) {
    this.client = new AtlassianClient(request);
    this.baseUrl = baseUrl.replace(/\/$/, '');
  }

  /** One page of issues for a JQL query. Follow `nextPageToken` to read more. */
  async searchIssues(
    jql: string,
    options: { fields?: string[]; maxResults?: number; nextPageToken?: string } = {}
  ): Promise<JiraSearchPage> {
    const response = await this.client.post(`${this.baseUrl}/rest/api/3/search/jql`, {
      jql,
      fields: options.fields ?? ['summary', 'status', 'updated'],
      maxResults: Math.min(options.maxResults ?? 50, 100),
      ...(options.nextPageToken ? { nextPageToken: options.nextPageToken } : {})
    });
    return this.client.json<JiraSearchPage>(response, `Jira search "${jql}"`);
  }

  /** Every issue matching the JQL, across pages. Stops after `limit` issues. */
  async searchAllIssues(jql: string, options: { fields?: string[]; limit?: number } = {}): Promise<JiraIssue[]> {
    const limit = options.limit ?? 500;
    const issues: JiraIssue[] = [];
    let nextPageToken: string | undefined;

    do {
      const page = await this.searchIssues(jql, { fields: options.fields, maxResults: 100, nextPageToken });
      issues.push(...page.issues);
      nextPageToken = page.isLast ? undefined : page.nextPageToken;
    } while (nextPageToken && issues.length < limit);

    return issues.slice(0, limit);
  }

  /** One issue by key, e.g. `PROJ-123`. */
  async getIssue(key: string, fields?: string[]): Promise<JiraIssue> {
    const response = await this.client.get(`${this.baseUrl}/rest/api/3/issue/${encodeURIComponent(key)}`, {
      fields: fields?.join(',')
    });
    return this.client.json<JiraIssue>(response, `Jira issue ${key}`);
  }

  /** Issues of the project configured in `HARBORRAG_V2_JIRA_PROJECT_KEY`. */
  async searchProjectIssues(options: { fields?: string[]; limit?: number } = {}): Promise<JiraIssue[]> {
    const project = config.atlassian.jiraProjectKey;
    if (!project) {
      throw new Error('HARBORRAG_V2_JIRA_PROJECT_KEY is not set in .env.');
    }
    return this.searchAllIssues(`project = "${project}" ORDER BY updated DESC`, options);
  }
}
