import { Buffer } from 'node:buffer';
import type { APIRequestContext, APIResponse } from '@playwright/test';
import { config } from '../../config/env';
import { sleep } from '../../utils/sleep';

/**
 * REST client for Jira and Confluence (Atlassian Cloud).
 *
 * Auth is Basic `email:api_token` from `.env`. Most specs only read: the POST here is the Jira issue search,
 * which takes its query in the body. The PUT and DELETE methods exist for the E2E specs that set up their own
 * Jira test data (see JiraWriter) and must only touch issues the spec labelled for its run.
 * Errors never include the token.
 */

const MAX_RETRIES = 3;

export class AtlassianNotConfiguredError extends Error {
  constructor(message = 'Atlassian is not configured. Set HARBORRAG_V2_ATLASSIAN_EMAIL and HARBORRAG_V2_ATLASSIAN_API_TOKEN in .env.') {
    super(message);
    this.name = 'AtlassianNotConfiguredError';
  }
}

/** True when the email and API token are set, so real Atlassian calls can be made. */
export function isAtlassianConfigured(): boolean {
  return Boolean(config.atlassian.email && config.atlassian.apiToken);
}

function authorizationHeader(): string {
  const { email, apiToken } = config.atlassian;
  if (!email || !apiToken) {
    throw new AtlassianNotConfiguredError();
  }
  return `Basic ${Buffer.from(`${email}:${apiToken}`, 'utf8').toString('base64')}`;
}

export type QueryParams = Record<string, string | number | boolean | undefined>;

export class AtlassianClient {
  constructor(private readonly request: APIRequestContext) {}

  /** GET an absolute URL. Pass query params as an object, not inside the URL. */
  get(url: string, params: QueryParams = {}): Promise<APIResponse> {
    return this.send(() => this.request.get(withQuery(url, params), { headers: headers(), failOnStatusCode: false }));
  }

  /** POST a JSON body. Used only for read-style queries such as Jira search. */
  post(url: string, data: unknown): Promise<APIResponse> {
    return this.send(() => this.request.post(url, { headers: headers(), data, failOnStatusCode: false }));
  }

  /** PUT a JSON body. Only for test-data setup (see the note on the class). */
  put(url: string, data: unknown): Promise<APIResponse> {
    return this.send(() => this.request.put(url, { headers: headers(), data, failOnStatusCode: false }));
  }

  /** DELETE a URL. Only for test-data cleanup of the run's own comments (see the note on the class). */
  delete(url: string): Promise<APIResponse> {
    return this.send(() => this.request.delete(url, { headers: headers(), failOnStatusCode: false }));
  }

  /** Reads a JSON body, or throws with the status and a short, token-free excerpt. */
  async json<T>(response: APIResponse, what: string): Promise<T> {
    if (!response.ok()) {
      const excerpt = (await response.text()).slice(0, 300);
      throw new Error(`${what} failed with HTTP ${response.status()}: ${excerpt}`);
    }
    return (await response.json()) as T;
  }

  private async send(attempt: () => Promise<APIResponse>): Promise<APIResponse> {
    let response = await attempt();
    for (let retry = 0; response.status() === 429 && retry < MAX_RETRIES; retry += 1) {
      const retryAfter = Number(response.headers()['retry-after']);
      await sleep((retryAfter > 0 ? retryAfter : 1) * 1000);
      response = await attempt();
    }
    return response;
  }
}

function headers(): Record<string, string> {
  return {
    Authorization: authorizationHeader(),
    Accept: 'application/json',
    'Content-Type': 'application/json'
  };
}

function withQuery(url: string, params: QueryParams): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) query.set(key, String(value));
  }
  return query.size > 0 ? `${url}?${query.toString()}` : url;
}
