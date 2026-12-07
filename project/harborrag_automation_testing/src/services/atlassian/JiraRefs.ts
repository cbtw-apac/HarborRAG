/** Document refs as the ingestion stores them for Jira issues and their attachments. */
export const jiraIssueRef = (project: string, key: string): string => `jira://${project}/${key}`;
export const jiraAttachmentRef = (project: string, key: string, id: string): string =>
  `jira://${project}/${key}/attachments/${id}`;
