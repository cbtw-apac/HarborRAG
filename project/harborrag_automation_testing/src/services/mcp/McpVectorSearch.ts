import type { McpClient } from './McpClient';

/** An attachment hit: source_item_id is jira://<PROJECT>/<issue>/attachments/<id>. */
const ATTACHMENT_SOURCE = /"source_item_id":"jira:\/\/[A-Z][A-Z0-9_]*\/[^"]+\/attachments\/\d+"/;

/**
 * Runs vector_search for one tenant. tenant_id is required by the tool schema; filters are optional
 * (for example { parent_source_item_id: 'jira://<PROJECT>/<ISSUE-KEY>' }).
 */
export function vectorSearch(
  mcp: McpClient,
  tenant: string,
  query: string,
  filters?: Record<string, unknown>
): Promise<Record<string, unknown>> {
  return mcp.callTool('vector_search', { query, top_k: 5, tenant_id: tenant, ...(filters ? { filters } : {}) });
}

/** vector_search with an explicit top_k (the default helper above returns 5). */
export function vectorSearchTopK(
  mcp: McpClient,
  tenant: string,
  query: string,
  topK: number,
  filters?: Record<string, unknown>
): Promise<Record<string, unknown>> {
  return mcp.callTool('vector_search', { query, top_k: topK, tenant_id: tenant, ...(filters ? { filters } : {}) });
}

/** The hit objects of a vector_search result (the first array in the result). */
export function hitsOf(result: Record<string, unknown>): Array<Record<string, unknown>> {
  return ((Object.values(result).find((value) => Array.isArray(value)) as unknown[] | undefined) ?? []) as Array<Record<string, unknown>>;
}

/** A chunk of a vector_search result, for exact comparisons: chunk id and content. */
export type ChunkSnapshot = { chunk_id: string; content: string };

/**
 * The hit objects of one vector_search. A hit is { id, text, score, relevance, metadata }: id is the chunk id,
 * text is the chunk content, and metadata carries issue_key, source_item_id, document_id and the rest.
 */
export async function searchHits(
  mcp: McpClient,
  tenant: string,
  query: string,
  topK: number,
  filters?: Record<string, unknown>
): Promise<Array<Record<string, unknown>>> {
  return hitsOf(await vectorSearchTopK(mcp, tenant, query, topK, filters));
}

/**
 * Hits whose metadata.source_item_id is the given ref, for example confluence://<SPACE>/<page id>. The comparison is
 * exact, so a page id never matches a longer id that starts with it, and a chunk text cannot match by accident.
 */
export function hitsFromSource(hits: Array<Record<string, unknown>>, sourceRef: string): Array<Record<string, unknown>> {
  return hits.filter((hit) => {
    const metadata = hit.metadata as Record<string, unknown> | undefined;
    return metadata?.source_item_id === sourceRef;
  });
}

/** Hits whose text, or metadata, contains every given text. */
export function mentioning(hits: Array<Record<string, unknown>>, ...texts: string[]): Array<Record<string, unknown>> {
  return hits.filter((hit) => {
    const text = JSON.stringify(hit);
    return texts.every((value) => text.includes(value));
  });
}

/** The chunk id of each hit, in hit order. */
export function chunkIds(hits: Array<Record<string, unknown>>): string[] {
  return hits.map((hit) => String(hit.id));
}

/** Chunk id and content of each hit, sorted by chunk id, for an exact comparison. */
export function chunkSnapshot(hits: Array<Record<string, unknown>>): ChunkSnapshot[] {
  return hits
    .map((hit) => ({ chunk_id: String(hit.id), content: String(hit.text ?? '') }))
    .sort((a, b) => a.chunk_id.localeCompare(b.chunk_id));
}

/**
 * Hits whose chunk belongs to an attachment. The MCP hit carries no document_kind; the attachment is identified by
 * source_item_id (jira://<PROJECT>/<issue>/attachments/<id>). The issue description of the attachment's issue lists the unsupported
 * file and its keywords on purpose, so a keyword match on an issue chunk is expected; only an attachment chunk
 * carrying the keyword means the file was ingested. parentKey limits the match to attachments of one issue.
 */
export function attachmentHitsContaining(result: Record<string, unknown>, keyword: string, parentKey?: string): string[] {
  const hits = Object.values(result).find((value) => Array.isArray(value)) as unknown[] | undefined;
  return (hits ?? [])
    .map((hit) => JSON.stringify(hit))
    .filter(
      (text) =>
        ATTACHMENT_SOURCE.test(text) &&
        text.includes(keyword) &&
        (parentKey === undefined || new RegExp(`"source_item_id":"jira://[A-Z][A-Z0-9_]*/${parentKey}/attachments/`).test(text))
    );
}
