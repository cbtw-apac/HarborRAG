import type { APIRequestContext } from '@playwright/test';
import { config } from '../../config/env';
import { AtlassianClient } from './AtlassianClient';
import { listAll } from './ConfluenceV2';

export type ConfluencePage = {
  id: string;
  title: string;
  status?: string;
  spaceId?: string;
  version?: { number: number; createdAt?: string };
  body?: { storage?: { value: string; representation: string } };
};

/**
 * Read-only Confluence Cloud REST API v2 (see ConfluenceV2.ts). `confluenceUrl` includes the `/wiki` context path,
 * e.g. https://your-site.atlassian.net/wiki.
 */
export class ConfluenceService {
  private readonly client: AtlassianClient;
  private readonly baseUrl: string;
  private readonly spaceIds = new Map<string, string>();

  constructor(request: APIRequestContext, baseUrl: string = config.atlassian.confluenceUrl) {
    this.client = new AtlassianClient(request);
    this.baseUrl = baseUrl.replace(/\/$/, '');
  }

  /** The space ID for a space key (v2 filters by space ID, not key). */
  async spaceIdOf(spaceKey: string): Promise<string> {
    const cached = this.spaceIds.get(spaceKey);
    if (cached) return cached;
    const spaces = await listAll<{ id: string; key: string }>(this.client, this.baseUrl, '/spaces', { keys: spaceKey });
    const space = spaces.find((item) => item.key === spaceKey);
    if (!space) throw new Error(`Confluence space ${spaceKey} not found`);
    this.spaceIds.set(spaceKey, String(space.id));
    return String(space.id);
  }

  /** The space key for a space ID. */
  async spaceKeyOf(spaceId: string): Promise<string> {
    const response = await this.client.get(`${this.baseUrl}/api/v2/spaces/${encodeURIComponent(spaceId)}`);
    const space = await this.client.json<{ key: string }>(response, `Confluence space ${spaceId}`);
    return space.key;
  }

  /** One page by ID. Pass `withBody: true` to include the storage-format body. */
  async getPage(id: string, options: { withBody?: boolean } = {}): Promise<ConfluencePage> {
    const response = await this.client.get(`${this.baseUrl}/api/v2/pages/${encodeURIComponent(id)}`, {
      'body-format': options.withBody ? 'storage' : undefined
    });
    return this.client.json<ConfluencePage>(response, `Confluence page ${id}`);
  }

  /** Current pages in a space with exactly this title (Confluence titles are unique per space). */
  async findPagesByTitle(spaceKey: string, title: string): Promise<ConfluencePage[]> {
    const spaceId = await this.spaceIdOf(spaceKey);
    return listAll<ConfluencePage>(this.client, this.baseUrl, '/pages', { 'space-id': spaceId, title, status: 'current' });
  }

  /**
   * Page IDs that the Confluence search index returns for a CQL query. v2 has no search endpoint, and the connector
   * reads this index, so a page is only ingested once it is listed here. Use it to wait for the index, never as the
   * source of test data: the data comes from the v2 reads.
   */
  async searchIndexedPageIds(cql: string): Promise<string[]> {
    const response = await this.client.get(`${this.baseUrl}/rest/api/content/search`, { cql, limit: 100 });
    const body = await this.client.json<{ results: Array<{ id: string }> }>(response, `Confluence search index "${cql}"`);
    return body.results.map((page) => String(page.id));
  }

  /**
   * Current pages in a space that carry a global label, with their current version. The label is looked up by name
   * first; a label that does not exist has no pages.
   */
  async findPagesByLabel(spaceKey: string, label: string): Promise<ConfluencePage[]> {
    const labels = await listAll<{ id: string; name: string }>(this.client, this.baseUrl, '/labels', { prefix: 'global' });
    const labelId = labels.find((item) => item.name === label)?.id;
    if (!labelId) return [];
    const spaceId = await this.spaceIdOf(spaceKey);
    const labelled = await listAll<{ id: string }>(this.client, this.baseUrl, `/labels/${encodeURIComponent(labelId)}/pages`);
    const pages: ConfluencePage[] = [];
    for (const { id } of labelled) {
      const page = await this.getPage(String(id));
      if (page.spaceId === spaceId && page.status === 'current') pages.push(page);
    }
    return pages;
  }
}
