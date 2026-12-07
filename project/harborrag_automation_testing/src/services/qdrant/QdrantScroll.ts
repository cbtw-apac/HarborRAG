import { qdrantClient, type QdrantPoint } from './QdrantClient';

/** Every point of a collection that matches the filter, across scroll pages (at most 100 pages of 256). */
export async function scrollAll(collection: string, filter: Record<string, unknown>): Promise<QdrantPoint[]> {
  const points: QdrantPoint[] = [];
  let offset: string | number | null = null;
  for (let page = 0; page < 100; page++) {
    const result = await qdrantClient.scroll({ limit: 256, filter, withPayload: true, offset }, collection);
    points.push(...result.points);
    offset = result.nextOffset;
    if (offset === null) break;
  }
  return points;
}
