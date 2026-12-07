import { falkorGraphClient, type FalkorGraphClient } from './FalkorGraphClient';
import { CHUNK_ENTITY_TYPE, ingestedGraphQuery, type GraphEdgeType } from './GraphSearchConfig';

/** One node of the graph with the number of edges counted for it. */
export type EdgeCount = { id: string; count: number };

/** A source node (issue, page, attachment...) found by its node_key. */
export type SourceNode = { entity: string; logical: string };

/**
 * Reads the graph that an ingestion wrote, for any connector. The connector's node names are passed in
 * (`entity_type`, `logical_id`), so a Jira, a Confluence or a SharePoint check uses the same methods.
 * The Cypher itself lives in GraphSearchConfig.ts (`ingestedGraphQuery`).
 */
export class IngestionGraphReader {
  constructor(
    private readonly graphName: string,
    private readonly client: FalkorGraphClient = falkorGraphClient
  ) {}

  private async count(cypher: string, params: Record<string, string>): Promise<number> {
    const rows = await this.client.query<{ c: number | string }>(this.graphName, cypher, params);
    return Number(rows[0]?.c ?? 0);
  }

  /** Number of nodes of one entity_type. */
  countEntities(entityType: string): Promise<number> {
    return this.count(ingestedGraphQuery.countEntities, { entityType });
  }

  /** Number of nodes of one entity_type with one logical_id (1 when it exists exactly once). */
  countEntity(entityType: string, logicalId: string): Promise<number> {
    return this.count(ingestedGraphQuery.countEntity, { entityType, logicalId });
  }

  /** logical_id of every node of one entity_type, sorted. */
  async logicalIds(entityType: string): Promise<string[]> {
    const rows = await this.client.query<{ id: string }>(this.graphName, ingestedGraphQuery.logicalIds, { entityType });
    return rows.map((row) => String(row.id)).sort();
  }

  /** Number of `childType` nodes that one parent CONTAINS. */
  countContained(parentType: string, parentId: string, childType: string): Promise<number> {
    return this.count(ingestedGraphQuery.countContained, { parentType, parentId, childType });
  }

  /** For every node of one entity_type, how many outgoing edges of one type it has. */
  async edgeCounts(entityType: string, edge: GraphEdgeType): Promise<EdgeCount[]> {
    const rows = await this.client.query<{ id: string; n: number | string }>(this.graphName, ingestedGraphQuery.edgeCounts(edge), {
      entityType
    });
    return rows.map((row) => ({ id: String(row.id), count: Number(row.n) }));
  }

  /** `id:count` for each node, sorted. This is the form the specs compare against the source system. */
  async edgeCountLabels(entityType: string, edge: GraphEdgeType): Promise<string[]> {
    return (await this.edgeCounts(entityType, edge)).map((row) => `${row.id}:${row.count}`).sort();
  }

  /** For every document reached from a parent through `edge` (for example an attachment), its number of chunks. */
  async chunksPerDocument(parentType: string, edge: GraphEdgeType): Promise<number[]> {
    const rows = await this.client.query<{ n: number | string }>(this.graphName, ingestedGraphQuery.chunksPerDocument(edge), { parentType });
    return rows.map((row) => Number(row.n));
  }

  /** Number of `childType` nodes that the version of one parent CONTAINS (for example the comments of an issue). */
  countVersionChildren(parentType: string, parentId: string, childType: string): Promise<number> {
    return this.count(ingestedGraphQuery.countVersionChildren, { parentType, parentId, childType });
  }

  /** Number of chunk nodes. */
  countChunks(): Promise<number> {
    return this.countEntities(CHUNK_ENTITY_TYPE);
  }

  /** node_key -> logical_id for every node of one entity_type. */
  async logicalIdByNodeKey(entityType: string): Promise<Map<string, string>> {
    const rows = await this.client.query<{ nodeKey: string; logical: string }>(this.graphName, ingestedGraphQuery.nodeKeys, { entityType });
    return new Map(rows.map((row) => [String(row.nodeKey), String(row.logical)]));
  }

  /** node_key -> chunk node's logical_id (the chunk_id) for every chunk node. */
  chunkIdByNodeKey(): Promise<Map<string, string>> {
    return this.logicalIdByNodeKey(CHUNK_ENTITY_TYPE);
  }

  /** node_key -> { entity, logical } for the nodes of the given entity types (for example issue and attachment). */
  async sourceNodesByKey(entityTypes: string[]): Promise<Map<string, SourceNode>> {
    const nodes = new Map<string, SourceNode>();
    for (const entity of entityTypes) {
      for (const [nodeKey, logical] of await this.logicalIdByNodeKey(entity)) nodes.set(nodeKey, { entity, logical });
    }
    return nodes;
  }
}
