import { config } from '../../config/env';

export type QdrantPayload = Record<string, unknown>;
export type QdrantPointId = string | number;

export type QdrantPoint = {
  id: QdrantPointId;
  payload?: QdrantPayload | null;
  vector?: number[] | Record<string, number[]> | null;
  score?: number;
};

export type QdrantFilter = Record<string, unknown>;

type QdrantResponse<T> = {
  status: 'ok' | string;
  result: T;
  time?: number;
};

export type QdrantCollectionInfo = {
  status?: string;
  optimizer_status?: string;
  points_count?: number;
  indexed_vectors_count?: number;
  segments_count?: number;
  config?: Record<string, unknown>;
};

export type QdrantScrollOptions = {
  limit?: number;
  offset?: QdrantPointId | null;
  filter?: QdrantFilter;
  withPayload?: boolean | string[];
  withVector?: boolean;
};

/** Small REST client for reading Qdrant data during API/integration tests. */
export class QdrantClient {
  // The URL is read when a request is made, not when the client is created, so importing this file does not
  // require QDRANT_URL.
  constructor(
    private readonly baseUrlOverride?: string,
    private readonly apiKey: string | undefined = config.qdrant.apiKey,
    private readonly timeoutMs: number = config.qdrant.timeoutMs
  ) {}

  private get baseUrl(): string {
    return this.baseUrlOverride ?? config.qdrant.url;
  }

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const headers = new Headers(init.headers);
    headers.set('Accept', 'application/json');
    if (init.body) headers.set('Content-Type', 'application/json');
    if (this.apiKey) headers.set('api-key', this.apiKey);

    const response = await fetch(`${this.baseUrl.replace(/\/$/, '')}${path}`, {
      ...init,
      headers,
      signal: AbortSignal.timeout(this.timeoutMs)
    });

    if (!response.ok) {
      throw new Error(`Qdrant request failed (${response.status}): ${await response.text()}`);
    }

    const body = (await response.json()) as QdrantResponse<T>;
    if (body.status !== 'ok') throw new Error(`Qdrant returned status: ${body.status}`);
    return body.result;
  }

  async listCollections(): Promise<string[]> {
    const result = await this.request<{ collections: Array<{ name: string }> }>('/collections');
    return result.collections.map((collection) => collection.name);
  }

  async getCollectionInfo(collection = config.qdrant.collection): Promise<QdrantCollectionInfo> {
    return this.request<QdrantCollectionInfo>(`/collections/${encodeURIComponent(this.requireCollection(collection))}`);
  }

  async getPoints(ids: QdrantPointId[], collection = config.qdrant.collection): Promise<QdrantPoint[]> {
    return this.request<QdrantPoint[]>(`/collections/${encodeURIComponent(this.requireCollection(collection))}/points`, {
      method: 'POST',
      body: JSON.stringify({ ids, with_payload: true, with_vector: false })
    });
  }

  async scroll(options: QdrantScrollOptions = {}, collection = config.qdrant.collection): Promise<{ points: QdrantPoint[]; nextOffset: QdrantPointId | null }> {
    const result = await this.request<{ points: QdrantPoint[]; next_page_offset?: QdrantPointId | null }>(
      `/collections/${encodeURIComponent(this.requireCollection(collection))}/points/scroll`,
      {
        method: 'POST',
        body: JSON.stringify({
          limit: options.limit ?? 100,
          offset: options.offset,
          filter: options.filter,
          with_payload: options.withPayload ?? true,
          with_vector: options.withVector ?? false
        })
      }
    );
    return { points: result.points, nextOffset: result.next_page_offset ?? null };
  }

  async search(vector: number[], limit = 10, filter?: QdrantFilter, collection = config.qdrant.collection): Promise<QdrantPoint[]> {
    return this.request<QdrantPoint[]>(`/collections/${encodeURIComponent(this.requireCollection(collection))}/points/search`, {
      method: 'POST',
      body: JSON.stringify({ vector, limit, filter, with_payload: true, with_vector: false })
    });
  }

  private requireCollection(collection: string): string {
    if (!collection) throw new Error('Qdrant collection is missing. Set QDRANT_COLLECTION or pass collection explicitly.');
    return collection;
  }
}

export const qdrantClient = new QdrantClient();
