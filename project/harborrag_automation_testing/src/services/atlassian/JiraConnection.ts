import { JIRA_MAIN_ALLOWED_EXTENSIONS } from './JiraAttachments';

export type JiraConnectionInput = {
  /** Connection name in the HarborRAG project, e.g. jira-main. */
  name: string;
  baseUrl: string;
  email: string;
  apiToken: string;
  projectKey: string;
  /** The JQL limits the connection to these issues. */
  issueKeys: string[];
};

/**
 * Body of a Jira connection whose issues are selected by a JQL string (for example a label filter). Same settings as
 * jiraConnectionBody: attachments on, only the allowed extensions read.
 */
export function jiraConnectionBodyWithJql(input: { name: string; baseUrl: string; email: string; apiToken: string; jql: string }) {
  return {
    source_type: 'jira',
    name: input.name,
    credentials: { method: 'api_token', base_url: input.baseUrl, email: input.email, api_token: input.apiToken },
    config: {
      jql: input.jql,
      issue_types: [],
      statuses: [],
      labels: [],
      include_comments: true,
      include_attachments: true,
      include_changelog: false,
      include_attachment_text_in_content: true,
      max_attachment_size_bytes: 20971520,
      allowed_extensions: JIRA_MAIN_ALLOWED_EXTENSIONS,
      excluded_extensions: [],
      max_comments: 1000,
      max_attachments: 1000,
      max_changelog_items: 1000,
      fail_on_error: false
    },
    advanced: {}
  };
}

/**
 * Body of a Jira connection, with the same settings as jira-main in config/sources/connectors.yaml. Attachments are on
 * and only the allowed extensions are read; a file with any other extension must be skipped by the connector.
 */
export function jiraConnectionBody(input: JiraConnectionInput) {
  return {
    source_type: 'jira',
    name: input.name,
    credentials: { method: 'api_token', base_url: input.baseUrl, email: input.email, api_token: input.apiToken },
    config: {
      jql: `project = ${input.projectKey} AND key in (${input.issueKeys.join(',')})`,
      issue_types: [],
      statuses: [],
      labels: [],
      include_comments: true,
      include_attachments: true,
      include_changelog: false,
      include_attachment_text_in_content: true,
      max_attachment_size_bytes: 20971520,
      allowed_extensions: JIRA_MAIN_ALLOWED_EXTENSIONS,
      excluded_extensions: [],
      max_comments: 1000,
      max_attachments: 1000,
      max_changelog_items: 1000,
      fail_on_error: false
    },
    advanced: {}
  };
}
