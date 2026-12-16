import type { APIRequestContext } from '@playwright/test';
import { config } from '../../config/env';
import { McpClient } from './McpClient';

/** An MCP reader on the test's own request context, already initialized. Shared by the Jira and Confluence E2E specs. */
export async function openMcpReader(request: APIRequestContext): Promise<McpClient> {
  const client = new McpClient(request, config.mcp.url, config.mcp.readerKey ?? '');
  await client.initialize();
  return client;
}

/** One source as list_sources returns it (only the fields the checks use). */
export type McpSource = {
  source_id: string;
  connector_type: string;
  ingestion_state: string;
  last_successful_ingestion_at: string | null;
  active_document_count: number;
};

/** One document as list_documents returns it (only the fields the checks use). */
export type McpDocument = { document_id: string; title: string; connector_type: string; chunk_count: number };

/** One triplet as graph_triplet_search returns it (only the fields the checks use). */
export type McpTriplet = {
  predicate: string;
  subject: { entity_type?: string; source_scope_id: string };
  object: { entity_type?: string; title?: string; source_scope_id: string };
};

type Page<T> = { items: T[]; next_cursor?: string | null; completion?: { complete: boolean } };

/** Reads every page of a cursor-paged MCP list tool (the tools return at most 20 rows a page). */
async function listAllPages<T>(mcp: McpClient, name: string, tenant: string, itemsKey: string): Promise<{ items: T[]; complete: boolean }> {
  const items: T[] = [];
  let cursor: string | undefined;
  let complete = true;
  for (let page = 0; page < 100; page++) {
    const result = (await mcp.callTool(name, { tenant_id: tenant, limit: 20, ...(cursor ? { cursor } : {}) })) as Record<string, unknown> &
      Page<T>;
    items.push(...((result[itemsKey] as T[] | undefined) ?? []));
    complete = result.completion?.complete ?? true;
    cursor = result.next_cursor ?? undefined;
    if (!cursor) break;
  }
  return { items, complete };
}

/** Sources of one tenant (list_sources), every page. */
export async function listSources(mcp: McpClient, tenant: string): Promise<{ sources: McpSource[]; complete: boolean }> {
  const { items, complete } = await listAllPages<McpSource>(mcp, 'list_sources', tenant, 'sources');
  return { sources: items, complete };
}

/** Documents of one tenant (list_documents), every page. */
export async function listDocuments(mcp: McpClient, tenant: string): Promise<{ documents: McpDocument[]; complete: boolean }> {
  const { items, complete } = await listAllPages<McpDocument>(mcp, 'list_documents', tenant, 'documents');
  return { documents: items, complete };
}

/** Relation types the graph exposes (describe_graph, no tenant). */
export async function graphRelationTypes(mcp: McpClient): Promise<string[]> {
  const result = (await mcp.callTool('describe_graph', {})) as { layers: { relations: string[] } };
  return result.layers.relations;
}

/** Triplets of one subject (and predicate, when given) for one tenant (graph_triplet_search). */
export async function graphTriplets(
  mcp: McpClient,
  tenant: string,
  subject: string,
  predicate?: string
): Promise<{ outcome: string; triplets: McpTriplet[] }> {
  const result = (await mcp.callTool('graph_triplet_search', {
    tenant_id: tenant,
    subject,
    limit: 20,
    ...(predicate ? { predicate } : {})
  })) as { outcome: string; triplets: McpTriplet[] };
  return { outcome: result.outcome, triplets: result.triplets };
}
