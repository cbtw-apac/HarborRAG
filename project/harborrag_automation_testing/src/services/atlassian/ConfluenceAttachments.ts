/** Extensions the confluence-main connector reads (config/sources/connectors.yaml, settings.allowed_extensions). */
export const ALLOWED_EXTENSIONS_CONFLUENCE = [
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

export type ConfluenceAttachment = {
  id: string;
  title: string;
  mediaType: string;
  fileSize: number;
  version: number;
  /** When the attachment was first uploaded (Confluence createdAt). */
  createdAt: string;
  /** Date of its latest version (Confluence version.createdAt): the last_modified an attachment chunk should carry. */
  updatedAt: string;
};

/** Lower-case extension of a file name, without the dot ('' when there is none). */
export function extensionOf(fileName: string): string {
  const dot = fileName.lastIndexOf('.');
  return dot < 0 ? '' : fileName.slice(dot + 1).toLowerCase();
}

/** Splits attachments into the ones the connector must ingest and the ones it must skip. */
export function splitConfluenceAttachments(attachments: ConfluenceAttachment[]): {
  supported: ConfluenceAttachment[];
  unsupported: ConfluenceAttachment[];
} {
  const supported: ConfluenceAttachment[] = [];
  const unsupported: ConfluenceAttachment[] = [];
  for (const attachment of attachments) {
    (ALLOWED_EXTENSIONS_CONFLUENCE.includes(extensionOf(attachment.title)) ? supported : unsupported).push(attachment);
  }
  return { supported, unsupported };
}
