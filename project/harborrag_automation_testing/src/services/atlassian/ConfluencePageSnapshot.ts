import type { APIRequestContext } from '@playwright/test';
import { AtlassianClient } from './AtlassianClient';
import type { ConfluenceAttachment } from './ConfluenceAttachments';
import { ConfluenceService } from './ConfluenceService';
import { displayNamesOf, listAll } from './ConfluenceV2';

/** What Confluence holds for one page before an ingestion: the state the specs compare the ingested data against. */
export type ConfluencePageSnapshot = {
  id: string;
  title: string;
  version: number;
  spaceKey: string;
  spaceId: string;
  author: string | null;
  /** Current owner (the page's ownerId), which the backend stores as page_owner on text and table chunks. */
  owner: string | null;
  /** Distinct version authors, oldest first, as display names: the backend's page_contributors. */
  contributors: string[];
  createdAt: string;
  updatedAt: string;
  labels: string[];
  ancestorIds: string[];
  commentCount: number;
  /** Latest version date (version.createdAt) of each comment and reply: the last_modified a comment chunk carries. */
  commentLastModified: string[];
  commentAuthors: string[];
  attachments: ConfluenceAttachment[];
};

/** A display name, trimmed, or null when it is missing or blank (the backend skips such names too). */
function displayNameOrNull(name: string | undefined): string | null {
  const trimmed = name?.trim() ?? '';
  return trimmed === '' ? null : trimmed;
}

type V2Comment = { id: string; version?: { authorId?: string; createdAt?: string } };

/** Every reply below the given footer comments, at any depth. */
async function allReplies(client: AtlassianClient, base: string, parents: V2Comment[]): Promise<V2Comment[]> {
  const found: V2Comment[] = [];
  for (const parent of parents) {
    const children = await listAll<V2Comment>(client, base, `/footer-comments/${encodeURIComponent(parent.id)}/children`, {
      'body-format': 'storage'
    });
    found.push(...children, ...(await allReplies(client, base, children)));
  }
  return found;
}

/**
 * Reads one page with its labels, ancestors, comments, versions and attachments through the v2 API. `baseUrl` is the
 * Confluence site with the /wiki context path, without a trailing slash.
 */
export async function readConfluencePage(request: APIRequestContext, baseUrl: string, pageId: string): Promise<ConfluencePageSnapshot> {
  const client = new AtlassianClient(request);
  const base = baseUrl.replace(/\/$/, '');
  const raw = await client.json<{
    id: string;
    title: string;
    spaceId: string;
    authorId?: string;
    ownerId?: string;
    createdAt?: string;
    version?: { number?: number; createdAt?: string };
  }>(await client.get(`${base}/api/v2/pages/${encodeURIComponent(pageId)}`), `page ${pageId}`);

  const [labels, ancestors, footerComments, inlineComments, versions, attachments, spaceKey] = await Promise.all([
    listAll<{ name: string }>(client, base, `/pages/${pageId}/labels`),
    listAll<{ id: string }>(client, base, `/pages/${pageId}/ancestors`),
    listAll<V2Comment>(client, base, `/pages/${pageId}/footer-comments`, { 'body-format': 'storage' }),
    listAll<V2Comment>(client, base, `/pages/${pageId}/inline-comments`, { 'body-format': 'storage' }),
    listAll<{ number: number; authorId?: string }>(client, base, `/pages/${pageId}/versions`),
    listAll<{ id: string; title: string; createdAt?: string; mediaType?: string; fileSize?: number; version?: { number?: number; createdAt?: string } }>(
      client,
      base,
      `/pages/${pageId}/attachments`
    ),
    new ConfluenceService(request, base).spaceKeyOf(raw.spaceId)
  ]);
  // v2 lists only the top-level footer comments; replies come from each comment's children (nested replies too).
  const replies = await allReplies(client, base, footerComments as Array<{ id: string }>);
  const comments = [...footerComments, ...inlineComments, ...replies];
  const names = await displayNamesOf(client, base, [
    raw.authorId,
    raw.ownerId,
    ...comments.map((comment) => comment.version?.authorId),
    ...versions.map((version) => version.authorId)
  ]);
  const nameOf = (accountId: string | undefined): string => (accountId ? (names.get(accountId) ?? '') : '');

  return {
    id: pageId,
    title: raw.title,
    version: raw.version?.number ?? 0,
    spaceKey,
    spaceId: String(raw.spaceId),
    // The backend stores the creator's display name, else the last editor's (mappers.py _author); here the creator.
    author: nameOf(raw.authorId) || null,
    owner: displayNameOrNull(nameOf(raw.ownerId)),
    contributors: [
      ...new Set(
        [...versions]
          .sort((a, b) => a.number - b.number)
          .map((version) => displayNameOrNull(nameOf(version.authorId)))
          .filter((name): name is string => name !== null)
      )
    ],
    createdAt: raw.createdAt ?? '',
    updatedAt: raw.version?.createdAt ?? '',
    labels: labels.map((label) => label.name).sort(),
    ancestorIds: ancestors.map((ancestor) => String(ancestor.id)),
    commentCount: comments.length,
    commentLastModified: comments.map((comment) => comment.version?.createdAt ?? '').filter((date) => date !== ''),
    commentAuthors: comments.map((comment) => nameOf(comment.version?.authorId)).filter((name) => name !== ''),
    attachments: attachments.map((a) => ({
      id: String(a.id),
      title: a.title,
      mediaType: a.mediaType ?? '',
      fileSize: a.fileSize ?? 0,
      version: a.version?.number ?? 0,
      createdAt: a.createdAt ?? '',
      updatedAt: a.version?.createdAt ?? ''
    }))
  };
}
