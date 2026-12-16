import { expect, test } from '@playwright/test';
import { config, missingEnv } from '../config/env';
import { graphDataReader } from '../services/falkor/GraphDataReader';
import { IngestionGraphReader } from '../services/falkor/IngestionGraphReader';
import { scrollAll } from '../services/qdrant/QdrantScroll';
import type { QdrantPoint } from '../services/qdrant/QdrantClient';

/** What the two stores hold for a run tenant at one moment. The Qdrant part is missing when QDRANT_URL is not set. */
export type StoreSnapshot = {
  issueNodes: string[];
  commentNodes: number;
  chunkNodes: number;
  qdrant?: { chunkIdsByIssue: Record<string, string[]>; contentHashes: string[] };
};

export type Stores = { snapshot: StoreSnapshot; points: QdrantPoint[] };

/** The Qdrant checks need QDRANT_URL. Without it they are left out and the test report says so (CI fails instead). */
export function qdrantConfigured(): boolean {
  if (missingEnv('QDRANT_URL').length === 0) return true;
  if (config.isCI) throw new Error('QDRANT_URL must be set on CI');
  test
    .info()
    .annotations.push({
      type: 'skipped-check',
      description: 'Qdrant checks left out: QDRANT_URL not set in .env'
    });
  return false;
}

/** Qdrant points of one issue, by its issue_key. */
export const contentsOf = (points: QdrantPoint[], issueKey: string): string[] =>
  points
    .filter((point) => point.payload?.issue_key === issueKey)
    .map((point) => String(point.payload?.content));

/** Number of comment chunks of one issue in Qdrant. */
export const commentChunkCount = (points: QdrantPoint[], issueKey: string): number =>
  points.filter(
    (point) =>
      point.payload?.issue_key === issueKey && String(point.payload?.chunk_kind) === 'comment'
  ).length;

/**
 * Reads what FalkorDB and Qdrant hold for the tenant, checks that they agree with each other and with the run's
 * issues, and returns the snapshot. `step` only names the checks in the report. connectorType selects the Qdrant points.
 */
export async function readStores(
  tenant: string,
  step: string,
  issueKeys: string[],
  connectorType: string
): Promise<Stores> {
  const graphName = await graphDataReader.resolveGraphNameForTenant(tenant);
  expect(graphName, 'the run tenant must have a FalkorDB graph').toBeTruthy();
  const graph = new IngestionGraphReader(graphName!);
  const snapshot: StoreSnapshot = {
    issueNodes: await graph.logicalIds('jira_issue'),
    commentNodes: await graph.countEntities('comment'),
    chunkNodes: await graph.countChunks()
  };

  let points: QdrantPoint[] = [];
  if (qdrantConfigured()) {
    points = await scrollAll(`harborrag_${tenant}_evidence`, {
      must: [{ key: 'connector_type', match: { value: connectorType } }]
    });
    const chunkIdsByIssue: Record<string, string[]> = {};
    for (const point of points) {
      const key = String(point.payload?.issue_key);
      (chunkIdsByIssue[key] ??= []).push(String(point.payload?.chunk_id));
    }
    for (const ids of Object.values(chunkIdsByIssue)) ids.sort();
    snapshot.qdrant = {
      chunkIdsByIssue,
      contentHashes: points.map((point) => String(point.payload?.content_hash)).sort()
    };
  }

  // The graph holds one node per run issue (a duplicate node would show up twice) and chunk nodes.
  expect(snapshot.issueNodes, `${step}: FalkorDB holds one issue node per run issue`).toEqual(
    [...issueKeys].sort()
  );
  expect(snapshot.chunkNodes, `${step}: FalkorDB holds chunk nodes`).toBeGreaterThan(0);
  if (snapshot.qdrant) {
    const ids = Object.values(snapshot.qdrant.chunkIdsByIssue).flat();
    expect(new Set(ids).size, `${step}: no chunk_id appears twice in Qdrant`).toBe(ids.length);
    expect(
      Object.keys(snapshot.qdrant.chunkIdsByIssue).sort(),
      `${step}: Qdrant holds chunks of every run issue and of no other`
    ).toEqual([...issueKeys].sort());
    expect(snapshot.chunkNodes, `${step}: FalkorDB chunk nodes equal the Qdrant points`).toBe(
      points.length
    );
  }
  return { snapshot, points };
}

/** The chunks of these issues are exactly the ones the previous snapshot saw: the run did not touch them. */
export function expectChunksUntouched(
  prev: StoreSnapshot | undefined,
  now: StoreSnapshot,
  issueKeys: string[],
  why: string
): void {
  if (!prev?.qdrant || !now.qdrant) return;
  for (const key of issueKeys) {
    expect(now.qdrant.chunkIdsByIssue[key], `${key} chunks are untouched (${why})`).toEqual(
      prev.qdrant.chunkIdsByIssue[key]
    );
  }
}
