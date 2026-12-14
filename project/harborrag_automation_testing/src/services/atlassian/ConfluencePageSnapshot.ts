import type { APIRequestContext } from '@playwright/test';
import { AtlassianClient } from './AtlassianClient';
import type { ConfluenceAttachment } from './ConfluenceAttachments';

/** What Confluence holds for one page before an ingestion: the state the specs compare the ingested data against. */
export type ConfluencePageSnapshot = {
  id: string;
  title: string;
  version: number;
  spaceKey: string;
  spaceId: string;
  author: string | null;
  createdAt: string;
  updatedAt: string;
  labels: string[];
  ancestorIds: string[];
  commentCount: number;
  commentAuthors: string[];
  attachments: ConfluenceAttachment[];
};

/**
 * Reads one page with its labels, ancestors, comments and attachments. `baseUrl` is the Confluence site with the /wiki
 * context path, without a trailing slash.
 */
export async function readConfluencePage(request: APIRequestContext, baseUrl: string, pageId: string): Promise<ConfluencePageSnapshot> {
  const client = new AtlassianClient(request);
  const page = await client.json<{
    id: string;
    title: string;
    version?: { number?: number; when?: string };
    space?: { key?: string; id?: number | string };
    history?: { createdDate?: string; createdBy?: { displayName?: string } };
    metadata?: { labels?: { results?: Array<{ name: string }> } };
    ancestors?: Array<{ id: string }>;
  }>(
    await client.get(`${baseUrl}/rest/api/content/${pageId}`, { expand: 'version,space,history.createdBy,metadata.labels,ancestors' }),
    `page ${pageId}`
  );
  const comments = await client.json<{ size?: number; results: Array<{ history?: { createdBy?: { displayName?: string } } }> }>(
    await client.get(`${baseUrl}/rest/api/content/${pageId}/child/comment`, { limit: 250, depth: 'all', expand: 'history.createdBy' }),
    `comments of ${pageId}`
  );
  const attachments = await client.json<{
    results: Array<{ id: string; title: string; metadata?: { mediaType?: string }; extensions?: { fileSize?: number }; version?: { number?: number } }>;
  }>(await client.get(`${baseUrl}/rest/api/content/${pageId}/child/attachment`, { limit: 250 }), `attachments of ${pageId}`);
  return {
    id: pageId,
    title: page.title,
    version: page.version?.number ?? 0,
    spaceKey: page.space?.key ?? '',
    spaceId: String(page.space?.id ?? ''),
    // The backend stores the creator's display name, else the last editor's (mappers.py _author); here the creator.
    author: page.history?.createdBy?.displayName ?? null,
    createdAt: page.history?.createdDate ?? '',
    updatedAt: page.version?.when ?? '',
    labels: (page.metadata?.labels?.results ?? []).map((label) => label.name).sort(),
    ancestorIds: (page.ancestors ?? []).map((ancestor) => String(ancestor.id)),
    commentCount: comments.results.length,
    commentAuthors: comments.results.map((comment) => comment.history?.createdBy?.displayName ?? '').filter((name) => name !== ''),
    attachments: attachments.results.map((a) => ({
      id: a.id,
      title: a.title,
      mediaType: a.metadata?.mediaType ?? '',
      fileSize: a.extensions?.fileSize ?? 0,
      version: a.version?.number ?? 0
    }))
  };
}
