// Qdrant check of the SharePoint payload fields (HARBORRAG-1358 step 3). Reads only the points of one run's documents,
// because the tenant is shared by all runs. The payload keeps site_id, drive_id, item_id, web_url, document_title,
// content_hash (also the ticket's sharepoint_hashes), author, created_at and last_modified; the others are not in the payload.

import { expect } from '@playwright/test';
import { scrollAll } from '../services/qdrant/QdrantScroll';
import type { QdrantPoint } from '../services/qdrant/QdrantClient';
import { falkorGraphClient } from '../services/falkor/FalkorGraphClient';
import { graphDataReader } from '../services/falkor/GraphDataReader';
import { qdrantConfigured } from './IngestionStores';

// FalkorDB check of the SharePoint graph (HARBORRAG-1358 step 4). Graph model: one sharepoint_file node per file
// (logical_id = the drive item id), -[:HAS_VERSION]-> document_version, chunks under the version (HAS_CHUNK, or
// CONTAINS through sections and tables) with entity_type 'chunk'.

/** Drive item id of a document: the last segment of its document_ref (sharepoint://site,drive,item-id). */
export const itemIdOf = (documentRef: string): string => documentRef.split('/').pop() ?? '';

export type SharePointGraphSnapshot = {
  /** Number of sharepoint_file nodes per logical_id, for the whole tenant graph. */
  fileNodes: Map<string, number>;
  /** Number of chunk nodes reachable from each file's version, per logical_id. */
  chunksByFile: Map<string, number>;
  /** File name stored on each sharepoint_file node (its name property), per logical_id. */
  names: Map<string, string>;
  /** Tenant-wide counts of the structure nodes, and the files reached from a drive or having a parent. */
  siteNodes: number;
  driveNodes: number;
  folderNodes: number;
  versionNodes: number;
  filesFromDrive: Set<string>;
  filesWithParent: Set<string>;
};

/** Reads the SharePoint file nodes and their chunks of the tenant graph. Empty when the tenant has no graph yet. */
export async function readSharePointGraph(tenant: string): Promise<SharePointGraphSnapshot> {
  const graphName = await graphDataReader.resolveGraphNameForTenant(tenant);
  const snapshot: SharePointGraphSnapshot = {
    fileNodes: new Map(),
    chunksByFile: new Map(),
    names: new Map(),
    siteNodes: 0,
    driveNodes: 0,
    folderNodes: 0,
    versionNodes: 0,
    filesFromDrive: new Set(),
    filesWithParent: new Set()
  };
  if (!graphName) return snapshot;

  const nodes = await falkorGraphClient.query<{ id: string; c: number | string }>(
    graphName,
    `MATCH (n) WHERE n.entity_type = 'sharepoint_file' RETURN n.logical_id AS id, count(n) AS c`
  );
  for (const row of nodes) snapshot.fileNodes.set(String(row.id), Number(row.c));

  const names = await falkorGraphClient.query<{ id: string; name: string }>(
    graphName,
    `MATCH (n) WHERE n.entity_type = 'sharepoint_file' RETURN n.logical_id AS id, n.name AS name`
  );
  for (const row of names) snapshot.names.set(String(row.id), String(row.name));

  const chunks = await falkorGraphClient.query<{ id: string; n: number | string }>(
    graphName,
    `MATCH (f)-[:HAS_VERSION]->(v)
     WHERE f.entity_type = 'sharepoint_file'
     OPTIONAL MATCH (v)-[:HAS_CHUNK|CONTAINS*1..3]->(c) WHERE c.entity_type = 'chunk'
     RETURN f.logical_id AS id, count(DISTINCT c) AS n`
  );
  for (const row of chunks) snapshot.chunksByFile.set(String(row.id), Number(row.n));

  const count = async (query: string): Promise<number> => {
    const rows = await falkorGraphClient.query<{ c: number | string }>(graphName, query);
    return Number(rows[0]?.c ?? 0);
  };
  snapshot.siteNodes = await count(`MATCH (n) WHERE n.entity_type = 'sharepoint_site' RETURN count(n) AS c`);
  snapshot.driveNodes = await count(`MATCH (n) WHERE n.entity_type = 'sharepoint_drive' RETURN count(n) AS c`);
  snapshot.folderNodes = await count(`MATCH (n) WHERE n.entity_type = 'sharepoint_folder' RETURN count(n) AS c`);
  snapshot.versionNodes = await count(
    `MATCH (f)-[:HAS_VERSION]->(v) WHERE f.entity_type = 'sharepoint_file' RETURN count(DISTINCT v) AS c`
  );

  const fromDrive = await falkorGraphClient.query<{ id: string }>(
    graphName,
    `MATCH (d)-[*1..8]->(f) WHERE d.entity_type = 'sharepoint_drive' AND f.entity_type = 'sharepoint_file'
     RETURN DISTINCT f.logical_id AS id`
  );
  for (const row of fromDrive) snapshot.filesFromDrive.add(String(row.id));

  const withParent = await falkorGraphClient.query<{ id: string }>(
    graphName,
    `MATCH (p)-[]->(f) WHERE f.entity_type = 'sharepoint_file' RETURN DISTINCT f.logical_id AS id`
  );
  for (const row of withParent) snapshot.filesWithParent.add(String(row.id));
  return snapshot;
}

/**
 * Asserts that the graph holds one file node per succeeded document of the run, each file has chunks, and the chunk
 * nodes of the run's files equal the Qdrant points of the run.
 */
export function expectSharePointGraph(
  snapshot: SharePointGraphSnapshot,
  itemIds: string[],
  qdrantPointCount: number | undefined,
  step: string
): void {
  for (const id of itemIds) {
    expect(snapshot.fileNodes.get(id) ?? 0, `${step}: one sharepoint_file node for ${id}`).toBe(1);
    expect(snapshot.chunksByFile.get(id) ?? 0, `${step}: ${id} has chunk nodes`).toBeGreaterThan(0);
  }
  if (qdrantPointCount !== undefined) {
    const total = itemIds.reduce((sum, id) => sum + (snapshot.chunksByFile.get(id) ?? 0), 0);
    expect(total, `${step}: FalkorDB chunk nodes of the run equal the Qdrant points`).toBe(qdrantPointCount);
  }
  expect(snapshot.siteNodes, `${step}: one sharepoint_site node`).toBe(1);
  expect(snapshot.driveNodes, `${step}: one sharepoint_drive node`).toBe(1);
  expect(snapshot.folderNodes, `${step}: sharepoint_folder nodes exist for the file paths`).toBeGreaterThan(0);
  expect(snapshot.versionNodes, `${step}: one document_version per sharepoint_file`).toBe(itemIds.length);
  for (const id of itemIds) {
    expect(snapshot.filesFromDrive.has(id), `${step}: ${id} is reachable from the drive`).toBe(true);
    expect(snapshot.filesWithParent.has(id), `${step}: ${id} has a parent (folder or drive)`).toBe(true);
  }
}

/** Payload fields a SharePoint chunk must carry, non-empty. */
export const REQUIRED_FIELDS = [
  'item_id',
  'site_id',
  'drive_id',
  'document_title',
  'web_url',
  'content_hash',
  'author',
  'created_at',
  'last_modified'
];

/** Points of the given documents (metadata.document_id of the run) in the tenant's evidence collection. */
export async function readSharePointPoints(tenant: string, documentIds: string[]): Promise<QdrantPoint[]> {
  if (!qdrantConfigured() || documentIds.length === 0) return [];
  return scrollAll(`harborrag_${tenant}_evidence`, {
    must: [
      { key: 'connector_type', match: { value: 'sharepoint' } },
      { key: 'document_id', match: { any: documentIds } }
    ]
  });
}

/**
 * Asserts the payload of every chunk: connector_type sharepoint, the required fields set, no chunk id twice, and every
 * document of the run has at least one chunk.
 */
export function expectSharePointPayloads(points: QdrantPoint[], documentIds: string[], step: string): void {
  expect(points.length, `${step}: chunks of the run are in Qdrant`).toBeGreaterThan(0);
  expect(new Set(points.map((point) => String(point.id))).size, `${step}: no chunk id twice`).toBe(points.length);
  for (const point of points) {
    const payload = point.payload ?? {};
    expect(payload.connector_type, `${step}: connector_type of ${point.id}`).toBe('sharepoint');
    for (const field of REQUIRED_FIELDS) {
      expect(String(payload[field] ?? '').length, `${step}: ${field} of ${point.id}`).toBeGreaterThan(0);
    }
  }
  const withChunks = new Set(points.map((point) => String((point.payload ?? {}).document_id)));
  expect(withChunks.size, `${step}: every document of the run has chunks`).toBe(documentIds.length);
}

/**
 * Asserts that the file name on each graph node equals the document_title of its chunks in Qdrant (both come from the
 * SharePoint item name). Compares the values, so it needs no Graph token.
 */
export function expectSharePointGraphNames(snapshot: SharePointGraphSnapshot, points: QdrantPoint[], step: string): void {
  const titles = new Map<string, string>();
  for (const point of points) {
    const payload = point.payload ?? {};
    const itemId = String(payload.item_id ?? '');
    if (itemId && !titles.has(itemId)) titles.set(itemId, String(payload.document_title ?? ''));
  }
  for (const [itemId, title] of titles) {
    expect(snapshot.names.get(itemId), `${step}: graph name of ${itemId} equals its document_title`).toBe(title);
  }
}
