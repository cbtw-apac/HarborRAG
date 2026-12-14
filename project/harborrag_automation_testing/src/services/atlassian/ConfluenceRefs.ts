import type { APIRequestContext } from '@playwright/test';
import { ConfluenceService } from './ConfluenceService';

/** Document refs as the ingestion stores them for Confluence pages and their attachments. */
export const confluencePageRef = (space: string, pageId: string): string => `confluence://${space}/${pageId}`;
export const confluenceAttachmentRef = (space: string, pageId: string, attachmentId: string): string =>
  `confluence://${space}/${pageId}/attachments/${attachmentId}`;

/** Page document refs only: attachment refs contain /attachments/. */
export const pageDocRefs = (refs: string[]): string[] => refs.filter((ref) => !ref.includes('/attachments/'));

/**
 * Pages of one space that carry a label, found by CQL. Fails unless exactly `expectedCount` pages come back, so a stale
 * page that still has the label stops the run instead of being ingested as one of its pages.
 */
export async function findPagesByLabel(
  request: APIRequestContext,
  input: { label: string; space: string; expectedCount: number }
): Promise<Array<{ id: string; title: string }>> {
  const cql = `label = "${input.label}" and space = "${input.space}" and type = page`;
  const found = (await new ConfluenceService(request).searchContent(cql, { limit: 50 })).results;
  if (found.length !== input.expectedCount) {
    throw new Error(`expected ${input.expectedCount} pages with label ${input.label} in ${input.space}, found ${found.length}`);
  }
  return found.map((page) => ({ id: String(page.id), title: page.title }));
}

/** The id of the one page with this title. Throws when no page or more than one page has it. */
export function pageIdByTitle(pages: Array<{ id: string; title: string }>, title: string): string {
  const hits = pages.filter((page) => page.title === title);
  if (hits.length !== 1) throw new Error(`expected one page titled "${title}", found ${hits.length}`);
  return hits[0].id;
}

/** Matches the source_item_id of a Confluence attachment chunk: confluence://<SPACE>/<page>/attachments/att<id>. */
const CONFLUENCE_ATTACHMENT_SOURCE = /"source_item_id":"confluence:\/\/[A-Z]+\/\d+\/attachments\/att\d+"/;

/** Hits that are Confluence attachment chunks and contain the keyword. The Jira helpers match Jira source ids only. */
export function confluenceAttachmentHitsContaining(hits: Array<Record<string, unknown>>, keyword: string): string[] {
  return hits.map((hit) => JSON.stringify(hit)).filter((text) => CONFLUENCE_ATTACHMENT_SOURCE.test(text) && text.includes(keyword));
}
