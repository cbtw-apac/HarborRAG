import type { APIRequestContext, APIResponse } from '@playwright/test';
import { config } from '../../config/env';
import { sleep } from '../../utils/sleep';

export type AuthRole =
  | 'default'
  | 'admin'
  | 'editor'
  | 'reader'
  | 'other-reader'
  | 'expired'
  | 'reader-expired'
  | 'tenant-b-admin'
  | 'hmac';

export type RequestOptions = Parameters<APIRequestContext['get']>[1] & {
  auth?: AuthRole | 'none';
};

const RATE_LIMIT_DEFAULT_DELAY_MS = 500;

// Maps each role to the token that represents it. Add a new role here (and to
// `AuthRole` above) to make it available as `{ auth: '<role>' }` everywhere
// without touching request call sites.
const ROLE_TOKENS: Record<AuthRole, string | undefined> = {
  default: config.adminApiToken,
  admin: config.adminApiToken,
  editor: config.editorApiToken,
  reader: config.readerApiToken,
  'other-reader': config.v2.otherReaderApiToken,
  expired: config.adminExpiredApiToken,
  'reader-expired': config.readerExpiredApiToken,
  'tenant-b-admin': config.projectsConnections.tenantBAdminApiToken,
  hmac: config.adminApiToken
};

/** The bearer token configured for a role, or undefined when it is not set in .env. */
export function roleToken(role: AuthRole): string | undefined {
  return ROLE_TOKENS[role];
}

/** Adds the Authorization header for `options.auth` (default: admin). `'none'` sends no header. */
export function applyAuth(options: RequestOptions = {}): RequestOptions {
  const { auth = 'default', ...requestOptions } = options;

  if (auth === 'none') {
    return requestOptions;
  }

  const token = ROLE_TOKENS[auth];

  if (!token) {
    return requestOptions;
  }

  return {
    ...requestOptions,
    headers: {
      ...requestOptions.headers,
      Authorization: `Bearer ${token}`
    }
  };
}

/**
 * The real API guards `/graph/*` and the connections/projects routes with a
 * capacity limiter that returns 429 (with a `Retry-After` header) under
 * concurrent load. Retrying keeps tests asserting real business logic instead
 * of flaking on shared-capacity noise from running many specs in parallel.
 */
export async function withRateLimitRetry(
  send: () => Promise<APIResponse>,
  maxRetries = 3
): Promise<APIResponse> {
  let response = await send();

  for (let attempt = 0; response.status() === 429 && attempt < maxRetries; attempt += 1) {
    const retryAfterSeconds = Number(response.headers()['retry-after']);
    const delayMs =
      Number.isFinite(retryAfterSeconds) && retryAfterSeconds > 0
        ? retryAfterSeconds * 1000
        : RATE_LIMIT_DEFAULT_DELAY_MS * 2 ** attempt;

    await sleep(delayMs);
    response = await send();
  }

  return response;
}

export class BaseApiClient {
  constructor(protected readonly request: APIRequestContext) {}

  protected async get(url: string, options?: RequestOptions): Promise<APIResponse> {
    return withRateLimitRetry(() => this.request.get(url, applyAuth(options)));
  }

  protected async post(url: string, options?: RequestOptions): Promise<APIResponse> {
    return withRateLimitRetry(() => this.request.post(url, applyAuth(options)));
  }

  protected async put(url: string, options?: RequestOptions): Promise<APIResponse> {
    return withRateLimitRetry(() => this.request.put(url, applyAuth(options)));
  }

  protected async patch(url: string, options?: RequestOptions): Promise<APIResponse> {
    return withRateLimitRetry(() => this.request.patch(url, applyAuth(options)));
  }

  protected async delete(url: string, options?: RequestOptions): Promise<APIResponse> {
    return withRateLimitRetry(() => this.request.delete(url, applyAuth(options)));
  }
}
