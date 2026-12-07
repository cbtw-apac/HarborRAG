import type { APIRequestContext } from '@playwright/test';
import { config } from '../../config/env';
import { AtlassianClient } from './AtlassianClient';

export type ConfluencePage = {
  id: string;
  type: string;
  title: string;
  status?: string;
  version?: { number: number; when?: string };
  space?: { key: string; name?: string };
  body?: { storage?: { value: string; representation: string } };
  _links?: { webui?: string; base?: string };
};

export type ConfluenceSearchResult = {
  results: ConfluencePage[];
  start: number;
  limit: number;
  size: number;
  _links?: { next?: string };
};

/**
 * Read-only Confluence Cloud REST API. `confluenceUrl` includes the `/wiki` context path,
 * e.g. https://your-site.atlassian.net/wiki.
 */
export class ConfluenceService {
  private readonly client: AtlassianClient;
  private readonly baseUrl: string;

  constructor(request: APIRequestContext, baseUrl: string = config.atlassian.confluenceUrl) {
    this.client = new AtlassianClient(request);
    this.baseUrl = baseUrl.replace(/\/$/, '');
  }

  /** Pages matching a CQL query, e.g. `space = "ENG" and type = page`. */
  async searchContent(cql: string, options: { limit?: number; start?: number } = {}): Promise<ConfluenceSearchResult> {
    const response = await this.client.get(`${this.baseUrl}/rest/api/content/search`, {
      cql,
      limit: Math.min(options.limit ?? 25, 100),
      start: options.start ?? 0,
      expand: 'version,space'
    });
    return this.client.json<ConfluenceSearchResult>(response, `Confluence search "${cql}"`);
  }

  /** One page by ID. Pass `withBody: true` to include the storage-format body. */
  async getPage(id: string, options: { withBody?: boolean } = {}): Promise<ConfluencePage> {
    const expand = ['version', 'space', ...(options.withBody ? ['body.storage'] : [])].join(',');
    const response = await this.client.get(`${this.baseUrl}/rest/api/content/${encodeURIComponent(id)}`, { expand });
    return this.client.json<ConfluencePage>(response, `Confluence page ${id}`);
  }

  /** Current pages in the space configured in `HARBORRAG_V2_CONFLUENCE_SPACE_KEY`. */
  async listSpacePages(options: { limit?: number } = {}): Promise<ConfluenceSearchResult> {
    const space = config.atlassian.confluenceSpaceKey;
    if (!space) {
      throw new Error('HARBORRAG_V2_CONFLUENCE_SPACE_KEY is not set in .env.');
    }
    return this.searchContent(`space = "${space}" and type = page order by lastmodified desc`, options);
  }
}
