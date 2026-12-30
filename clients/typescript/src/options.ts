export interface HarborClientOptions {
  /** API origin, for example "http://localhost:8000". */
  baseUrl: string;
  /** Returns the HarborRAG key, sent as a bearer token; null sends no Authorization header. */
  getToken?: () => string | null | Promise<string | null>;
  fetchImpl?: typeof fetch;
}

export interface HarborRequestOptions {
  headers?: HeadersInit;
  /** Use a separate AbortController for each request that can be cancelled independently. */
  signal?: AbortSignal;
  /** Sent as X-Tenant-Id; a key belongs to one tenant, so it can only name that tenant unless the key's grants span every tenant. */
  tenant?: string;
}
