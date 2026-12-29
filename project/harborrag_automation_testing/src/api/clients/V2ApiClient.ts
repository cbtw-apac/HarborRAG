import type { APIRequestContext, APIResponse } from '@playwright/test';
import { config } from '../../config/env';
import { applyAuth, roleToken, withRateLimitRetry, type AuthRole } from './BaseApiClient';

/**
 * Low-level client for the HARBORRAG-1348..1435 (v2) API suites.
 *
 * Tokens come from the same role map as every other suite (`BaseApiClient`).
 * A test that needs a token which is not configured should call
 * `test.skip(!hasToken(...))` with a reason, rather than failing on a missing secret.
 */

export type Caller = AuthRole | 'none';

/** Shared error-envelope assertion (status, error.code, trace id); returns the parsed body. */
export { expectError } from '../../e2e/assertions';

/** A unique, DNS-safe id for test-owned resources, e.g. `chat-empty-lq3k9x2a`. */
export function uniqueId(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
}

/** Fixture names that the test data must provide (see the Jira stories' fixtures). */
export const fixtures = config.v2;

export const connectionRef = () => `${fixtures.projectId}/${fixtures.connectionId}`;

export function hasToken(caller: Exclude<Caller, 'none'>): boolean {
  return Boolean(roleToken(caller));
}

export type CallOptions = {
  caller?: Caller;
  headers?: Record<string, string>;
  query?: Record<string, string | number | boolean | undefined>;
  data?: unknown;
  /** Request timeout in ms; Playwright's default when not set. */
  timeout?: number;
};

/**
 * One HTTP call against the v2 API. `caller` picks the bearer token
 * (default `admin`); `none` sends no Authorization header at all.
 */
export async function call(
  request: APIRequestContext,
  method: 'GET' | 'PUT' | 'PATCH' | 'POST' | 'DELETE',
  path: string,
  options: CallOptions = {}
): Promise<APIResponse> {
  const { caller = 'admin', headers = {}, query, data, timeout } = options;

  const qs = new URLSearchParams();
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value !== undefined) qs.set(key, String(value));
  }
  const url = qs.size > 0 ? `${path}?${qs.toString()}` : path;

  // Same role -> token mapping and 429 retry as BaseApiClient; `caller: 'none'` sends no Authorization header.
  const { headers: finalHeaders } = applyAuth({ auth: caller, headers });

  return withRateLimitRetry(() =>
    request.fetch(url, { method, headers: finalHeaders, data, timeout, failOnStatusCode: false })
  );
}
