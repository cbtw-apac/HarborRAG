/**
 * Central place for the Cypher used to read FalkorDB. Keep every query here (instead of scattered inline strings)
 * so that when the HarborRAG graph schema changes (labels, property names), only this file needs updating.
 *
 * Nodes are identified by the `node_key` property; `logical_id` is a separate business identifier.
 */
export const graphSearchConfig = {
  /**
   * Every tenant graph carries a single `Tenant` node whose
   * `logical_id` is the tenant name the API accepts (e.g.
   * `e2e_jira_f01_<run id>`). Reading it back lets us resolve
   * "tenant name" -> "FalkorDB graph key" without reimplementing whatever
   * hashing scheme the backend uses to derive graph key names.
   */
  tenantIdentity: 'MATCH (t:Tenant) RETURN t.logical_id AS tenantId, t.name AS tenantName LIMIT 1'
} as const;

/** Edge types an ingestion writes. A Cypher relationship type cannot be a parameter, so it is limited to this list. */
export type GraphEdgeType = 'CONTAINS' | 'HAS_VERSION' | 'HAS_ATTACHMENT' | 'HAS_CHUNK';

/** entity_type of a chunk node, the same for every connector. */
export const CHUNK_ENTITY_TYPE = 'chunk';

/**
 * Cypher for checking the graph that an ingestion wrote. It does not depend on the connector: a connector names its
 * nodes through `entity_type` (for example 'jira_issue', 'confluence_page') and `logical_id`, and the callers pass
 * those as parameters. Graph model:
 *   project/space = a source entity, -[:CONTAINS]-> issue/page
 *   issue/page    = a source entity, -[:HAS_VERSION]-> document version, -[:HAS_ATTACHMENT]-> attachment
 *   attachment    = a source entity with its own -[:HAS_VERSION]-> version
 *   chunk         = entity_type 'chunk'; hangs from a version (HAS_CHUNK) or under its sections (CONTAINS)
 *   comment       = entity_type 'comment', reached from the issue's version through -[:CONTAINS]->
 */
export const ingestedGraphQuery = {
  /** Nodes of one entity_type. */
  countEntities: `MATCH (n) WHERE n.entity_type = $entityType RETURN count(n) AS c`,

  /** Nodes of one entity_type with one logical_id. */
  countEntity: `MATCH (n) WHERE n.entity_type = $entityType AND n.logical_id = $logicalId RETURN count(n) AS c`,

  /** logical_id of every node of one entity_type. */
  logicalIds: `MATCH (n) WHERE n.entity_type = $entityType RETURN n.logical_id AS id`,

  /** Children of one type that a parent CONTAINS. */
  countContained: `
    MATCH (p)-[:CONTAINS]->(c)
    WHERE p.entity_type = $parentType AND p.logical_id = $parentId AND c.entity_type = $childType
    RETURN count(c) AS c
  `,

  /** For every node of one entity_type, the number of outgoing edges of one type (0 when it has none). */
  edgeCounts: (edge: GraphEdgeType) => `
    MATCH (n) WHERE n.entity_type = $entityType
    OPTIONAL MATCH (n)-[r:${edge}]->()
    RETURN n.logical_id AS id, count(r) AS n
  `,

  /**
   * For every document reached from a parent through `edge` (for example an attachment), the number of chunks under
   * its version. Chunks hang directly from the version or under its sections and tables, so it follows up to three hops.
   */
  chunksPerDocument: (edge: GraphEdgeType) => `
    MATCH (p)-[:${edge}]->(d)-[:HAS_VERSION]->(v) WHERE p.entity_type = $parentType
    OPTIONAL MATCH (v)-[*1..3]->(c) WHERE c.entity_type = '${CHUNK_ENTITY_TYPE}'
    WITH d, count(DISTINCT c) AS n RETURN n
  `,

  /** Nodes of one type that the version of one parent CONTAINS (for example the comments of an issue). */
  countVersionChildren: `
    MATCH (p)-[:HAS_VERSION]->(v)-[:CONTAINS]->(c)
    WHERE p.entity_type = $parentType AND p.logical_id = $parentId AND c.entity_type = $childType
    RETURN count(c) AS c
  `,

  /** node_key and logical_id of every node of one entity_type. */
  nodeKeys: `MATCH (n) WHERE n.entity_type = $entityType RETURN n.node_key AS nodeKey, n.logical_id AS logical`
} as const;
