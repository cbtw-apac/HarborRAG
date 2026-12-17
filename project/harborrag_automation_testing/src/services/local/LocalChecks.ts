import { falkorGraphClient } from '../falkor/FalkorGraphClient';
import { scrollAll } from '../qdrant/QdrantScroll';

/**
 * Read side of the Local E2E specs: one ingested connection seen from Qdrant, FalkorDB and MCP hits.
 *
 * Layout (dev/v2.0.0):
 * - Qdrant collection `harborrag_<tenant>_evidence`, one point per chunk with payload `document_id`, `source_scope_id`,
 *   `source_item_id` (path relative to the connection's source_path), `connector_type`, `document_kind`,
 *   `document_title`, `content_hash`, `updated_at`.
 * - FalkorDB: DataSource (`attributes.connection_id` = `<project>/<connection>`) -CONTAINS-> SourceEntity
 *   (`entity_type` local_file, `logical_id` = relative path) -HAS_VERSION-> DocumentVersion -> ... -HAS_CHUNK-> Chunk.
 * - One connection = one `source_scope_id`. Retrieval filters by it, so runs in the shared tenant stay apart.
 */

const JSON_PREFIX = '__harbor_json_v1__:';

export type QdrantChunk = Record<string, unknown>;

function attributesOf(value: unknown): Record<string, unknown> {
  if (typeof value === 'string' && value.startsWith(JSON_PREFIX)) return JSON.parse(value.slice(JSON_PREFIX.length));
  return {};
}

/** source_scope_id of the DataSource made for `<project>/<connection>`. Throws when the graph has none. */
export async function scopeIdOf(graph: string, connectionRef: string): Promise<string> {
  const rows = await falkorGraphClient.query<{ scope: string; attrs: unknown }>(
    graph,
    'MATCH (d:DataSource) RETURN d.source_scope_id AS scope, d.attributes AS attrs'
  );
  const found = rows.find((row) => attributesOf(row.attrs).connection_id === connectionRef);
  if (!found) throw new Error(`no DataSource for connection ${connectionRef} in graph ${graph}`);
  return String(found.scope);
}

/** local_file nodes of a scope: relative path -> document id and number of chunks reached from it. */
export async function graphFiles(graph: string, scope: string): Promise<Record<string, { documentId: string | null; chunks: number }>> {
  const rows = await falkorGraphClient.query<{ rel: string; doc: string | null; chunks: number | string }>(
    graph,
    'MATCH (f:SourceEntity {source_scope_id: $scope, entity_type: "local_file"}) ' +
      'OPTIONAL MATCH (f)-[:HAS_VERSION]->(v:DocumentVersion) ' +
      'OPTIONAL MATCH (v)-[:CONTAINS|HAS_CHUNK*1..6]->(c:Chunk) ' +
      'RETURN f.logical_id AS rel, v.document_id AS doc, count(DISTINCT c) AS chunks',
    { scope }
  );
  return Object.fromEntries(rows.map((row) => [String(row.rel), { documentId: row.doc, chunks: Number(row.chunks) }]));
}

/** Relative paths of the files reachable from the scope's DataSource through CONTAINS edges. */
export async function graphReachableFiles(graph: string, scope: string): Promise<string[]> {
  const rows = await falkorGraphClient.query<{ rel: string }>(
    graph,
    'MATCH (d:DataSource {source_scope_id: $scope})-[:CONTAINS*1..12]->(f:SourceEntity {entity_type: "local_file"}) RETURN DISTINCT f.logical_id AS rel',
    { scope }
  );
  return rows.map((row) => String(row.rel)).sort();
}

/** Chunk payloads of a scope grouped by source_item_id (relative path). */
export async function qdrantDocs(tenant: string, scope: string): Promise<Record<string, QdrantChunk[]>> {
  const points = await scrollAll(`harborrag_${tenant}_evidence`, { must: [{ key: 'source_scope_id', match: { value: scope } }] });
  const grouped: Record<string, QdrantChunk[]> = {};
  for (const point of points) {
    const payload = point.payload as QdrantChunk;
    (grouped[String(payload.source_item_id ?? '')] ??= []).push(payload);
  }
  return grouped;
}

/** Relative paths of the hits whose text holds `keyword` (case-insensitive). */
export function hitPaths(hits: Array<Record<string, unknown>>, keyword: string): string[] {
  return hits
    .filter((hit) => String(hit.text ?? '').toLowerCase().includes(keyword.toLowerCase()))
    .map((hit) => {
      const meta = (hit.metadata ?? {}) as Record<string, unknown>;
      return String(meta.source_item_id ?? meta.relative_path ?? '?');
    });
}
