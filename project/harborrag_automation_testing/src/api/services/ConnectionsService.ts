import type { APIRequestContext, APIResponse } from '@playwright/test';
import {
  applyAuth,
  roleToken,
  withRateLimitRetry,
  type AuthRole,
  type RequestOptions
} from '../clients/BaseApiClient';

export { expectErrorBody } from '../../e2e/assertions';

export const sourceTypesPath = '/v1/admin/source-types';
export const connectionsPath = '/v1/admin/connections';
export const connectionUrl = (projectId: string, connectionId: string) =>
  `/v1/admin/projects/${encodeURIComponent(projectId)}/connections/${encodeURIComponent(connectionId)}`;
export const connectionTestUrl = (projectId: string, connectionId: string) =>
  `${connectionUrl(projectId, connectionId)}/test`;
export const readerConnectionsUrl = (projectId: string) =>
  `/v1/projects/${encodeURIComponent(projectId)}/connections`;

export type ConnectionsAuth = AuthRole | 'none';
// NonNullable first: Parameters<...>[1] is `Foo | undefined` because the
// parameter is optional, and `Omit`/`keyof` on a type unioned with
// `undefined` collapses to `never` (keyof undefined is never), silently
// dropping every property (including `headers`). Stripping `undefined`
// before `Omit` keeps `headers` etc. properly typed.
export type ConnectionsRequestOptions = Omit<
  NonNullable<Parameters<APIRequestContext['get']>[1]>,
  'data'
> & {
  auth?: ConnectionsAuth;
};

const CONNECTIONS_MAX_RETRIES = 4;

const send = (fn: () => Promise<APIResponse>) => withRateLimitRetry(fn, CONNECTIONS_MAX_RETRIES);

function requestOptions(options: ConnectionsRequestOptions = {}): Record<string, unknown> {
  return applyAuth(options as RequestOptions) as Record<string, unknown>;
}

/**
 * A no-op when RBAC isn't enforced (auth_mode=none): any/no token behaves
 * identically there, so a specific role's credential being unconfigured
 * shouldn't block a test that isn't itself asserting role-denial (those
 * tests already guard with `test.skip(!(await isRbacEnforced(request)))`
 * before reaching here, so this check is a no-op for them too).
 */
export async function requireConnectionsToken(
  request: APIRequestContext,
  auth: Exclude<AuthRole, 'default'>
): Promise<void> {
  if (!(await isRbacEnforced(request))) {
    return;
  }
  if (!roleToken(auth)) {
    throw new Error(`Token for auth="${auth}" is required for this connections test but is not configured.`);
  }
}

/** A valid connection id, unique per call: `conn-<name>-<timestamp>`. */
export function uniqueConnectionId(name: string): string {
  return `conn-${name}-${Date.now()}`.toLowerCase().slice(0, 63);
}

/**
 * Minimal valid connection payload for the `local_file` source type.
 *
 * Field names are code-verified against `ConnectionWriteRequest`
 * (connection_schemas.py:107-131 — the body's secrets/auth field is
 * `credentials`, not `auth`; `ApiModel` sets `extra="forbid"` in
 * harborrag_app/api/schemas.py:10-13) and `LocalFileSyncConfig`
 * (local_file.py:61-69 — the config field is `source_path`, not `path`).
 *
 * Reserve for tests specifically about local_file's own behavior: the server
 * 422s API-created local_file connections unless HARBORRAG_LOCAL_SOURCE_ROOT is set.
 */
export function localFileConnectionPayload(
  overrides: Record<string, unknown> = {}
): Record<string, unknown> {
  return {
    source_type: 'local_file',
    credentials: {},
    config: {
      source_path: `/data/fixtures/${Date.now()}`
    },
    ...overrides
  };
}

/**
 * A connection payload for tests that just need *a* valid, persistable
 * connection and don't care which source type. GitHub's "none" (public repo,
 * no credentials) method has no environment dependency.
 */
export function genericConnectionPayload(
  overrides: Record<string, unknown> = {}
): Record<string, unknown> {
  return {
    source_type: 'github',
    credentials: { method: 'none' },
    config: { repository_url: `https://github.com/acme/handbook-${Date.now()}` },
    ...overrides
  };
}

export const listSourceTypes = (
  request: APIRequestContext,
  category?: string,
  options: ConnectionsRequestOptions = {}
): Promise<APIResponse> =>
  send(() =>
    request.get(sourceTypesPath, {
      ...requestOptions(options),
      params: category === undefined ? undefined : { category }
    })
  );

let rbacEnforcedProbe: Promise<boolean> | undefined;

/**
 * Some environments run this API with `HARBORRAG_AUTH_MODE=none` (the dev
 * default): role/tenant-denial assertions cannot be verified there. Probed once
 * per worker (memoized) via a read-only reader-role call that should be 403
 * under real enforcement; call `test.skip(!(await isRbacEnforced(request)), '...')`
 * as the first line of any such test.
 */
export function isRbacEnforced(request: APIRequestContext): Promise<boolean> {
  if (!rbacEnforcedProbe) {
    rbacEnforcedProbe = listSourceTypes(request, undefined, { auth: 'reader' }).then(
      (response) => response.status() === 403,
      () => false
    );
  }
  return rbacEnforcedProbe;
}

export const listConnections = (
  request: APIRequestContext,
  params: Record<string, string | number | undefined> = {},
  options: ConnectionsRequestOptions = {}
): Promise<APIResponse> => {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) query.set(key, String(value));
  }
  const path = query.size > 0 ? `${connectionsPath}?${query.toString()}` : connectionsPath;

  return send(() => request.get(path, requestOptions(options)));
};

export const getConnection = (
  request: APIRequestContext,
  projectId: string,
  connectionId: string,
  options: ConnectionsRequestOptions = {}
): Promise<APIResponse> =>
  send(() => request.get(connectionUrl(projectId, connectionId), requestOptions(options)));

export const putConnection = (
  request: APIRequestContext,
  projectId: string,
  connectionId: string,
  data: object,
  options: ConnectionsRequestOptions = {}
): Promise<APIResponse> =>
  send(() => request.put(connectionUrl(projectId, connectionId), { ...requestOptions(options), data }));

export const deleteConnection = (
  request: APIRequestContext,
  projectId: string,
  connectionId: string,
  params: { purge?: boolean } = {},
  options: ConnectionsRequestOptions = {}
): Promise<APIResponse> => {
  const path = params.purge
    ? `${connectionUrl(projectId, connectionId)}?purge=true`
    : connectionUrl(projectId, connectionId);

  return send(() => request.delete(path, requestOptions(options)));
};

export const testConnection = (
  request: APIRequestContext,
  projectId: string,
  connectionId: string,
  data?: object,
  options: ConnectionsRequestOptions = {}
): Promise<APIResponse> =>
  send(() =>
    request.post(connectionTestUrl(projectId, connectionId), {
      ...requestOptions(options),
      ...(data === undefined ? {} : { data })
    })
  );

export const listReaderConnections = (
  request: APIRequestContext,
  projectId: string,
  params: Record<string, string | number | undefined> = {},
  options: ConnectionsRequestOptions = {}
): Promise<APIResponse> => {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) query.set(key, String(value));
  }
  const path =
    query.size > 0
      ? `${readerConnectionsUrl(projectId)}?${query.toString()}`
      : readerConnectionsUrl(projectId);

  return send(() => request.get(path, requestOptions(options)));
};

export type ConnectionResponseLike = Record<string, unknown> & {
  connection_id: string;
  source_type: string;
};

export function assertConnectionShape(body: unknown): asserts body is ConnectionResponseLike {
  if (!body || typeof body !== 'object') {
    throw new Error(`Expected a connection object, received ${JSON.stringify(body)}.`);
  }

  const connection = body as Record<string, unknown>;
  // Field is `connection_id`, not `id` — confirmed against ConnectionOut /
  // ConnectionChipOut in connection_schemas.py, which define no `id` field at all.
  if (typeof connection.connection_id !== 'string' || connection.connection_id === '') {
    throw new Error('Connection field connection_id must be a non-empty string.');
  }
  if (typeof connection.source_type !== 'string' || connection.source_type === '') {
    throw new Error('Connection field source_type must be a non-empty string.');
  }

  const serialized = JSON.stringify(connection);
  if (/"(credentials|auth)"\s*:\s*\{[^}]*"(token|password|api_token|secret)"\s*:\s*"(?!null)[^"]+"/i.test(serialized)) {
    throw new Error('Connection response appears to contain a raw secret value — it must be write-only.');
  }
}
