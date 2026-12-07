/** Same list as allowed_extensions of jira-main (config/sources/connectors.yaml). */
export const JIRA_MAIN_ALLOWED_EXTENSIONS = [
  'md',
  'markdown',
  'txt',
  'pdf',
  'docx',
  'doc',
  'epub',
  'odt',
  'pptx',
  'csv',
  'xlsx',
  'png',
  'jpg',
  'jpeg',
  'html'
];

/** One attachment of a Jira issue. */
export type JiraAttachment = { key: string; id: string; filename: string };

/** Splits attachments by extension. `supported` are the ones the connector must ingest; `unsupported` are the ones it must skip. */
export function splitAttachments(
  attachments: JiraAttachment[],
  allowedExtensions: string[] = JIRA_MAIN_ALLOWED_EXTENSIONS
): { supported: JiraAttachment[]; unsupported: JiraAttachment[] } {
  const supported: JiraAttachment[] = [];
  const unsupported: JiraAttachment[] = [];
  for (const attachment of attachments) {
    const extension = attachment.filename.split('.').pop()?.toLowerCase() ?? '';
    (allowedExtensions.includes(extension) ? supported : unsupported).push(attachment);
  }
  return { supported, unsupported };
}
