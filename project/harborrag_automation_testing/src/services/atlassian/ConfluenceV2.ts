import type { AtlassianClient, QueryParams } from './AtlassianClient';

/**
 * Helpers for the Confluence Cloud REST API v2 (`<confluenceUrl>/api/v2`). The v1 content endpoint
 * (`/rest/api/content/{id}`) answers HTTP 410 "deprecated endpoint has been removed" for the pages of the test site,
 * so every Confluence read and write in this framework goes through v2.
 */

/** Base of the v2 API for a Confluence site URL that includes the /wiki context path. */
export function v2Base(confluenceUrl: string): string {
  return `${confluenceUrl.replace(/\/$/, '')}/api/v2`;
}

type V2Page<T> = { results: T[]; _links?: { next?: string } };

/** Every item of a v2 list endpoint, following the `_links.next` cursor until the list ends. */
export async function listAll<T>(client: AtlassianClient, confluenceUrl: string, path: string, params: QueryParams = {}): Promise<T[]> {
  const origin = new URL(confluenceUrl).origin;
  const items: T[] = [];
  let url: string | undefined = `${v2Base(confluenceUrl)}${path}`;
  let query: QueryParams = { limit: 250, ...params };
  while (url) {
    const page: V2Page<T> = await client.json<V2Page<T>>(await client.get(url, query), `GET ${path}`);
    items.push(...page.results);
    // The next link already carries the query, so only the first request sends the parameters.
    url = page._links?.next ? new URL(page._links.next, origin).toString() : undefined;
    query = {};
  }
  return items;
}

/** Display names for account IDs, keyed by account ID. An account without a name maps to ''. */
export async function displayNamesOf(client: AtlassianClient, confluenceUrl: string, accountIds: Array<string | undefined>): Promise<Map<string, string>> {
  const ids = [...new Set(accountIds.filter((id): id is string => Boolean(id)))];
  const names = new Map<string, string>();
  for (let start = 0; start < ids.length; start += 100) {
    const body = await client.json<{ results: Array<{ accountId: string; displayName?: string }> }>(
      await client.post(`${v2Base(confluenceUrl)}/users-bulk`, { accountIds: ids.slice(start, start + 100) }),
      'users-bulk'
    );
    for (const user of body.results) names.set(user.accountId, user.displayName ?? '');
  }
  return names;
}
