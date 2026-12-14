import type { APIRequestContext } from '@playwright/test';
import { config } from '../../config/env';
import { AtlassianClient } from './AtlassianClient';

/** A page as the E2E spec needs it: title, version number and the storage-format body. */
export type StoredPage = { id: string; title: string; version: number; storage: string };

/** Storage-format body (Confluence XHTML) of a new page, comment or edit. */
const storageBody = (value: string) => ({ storage: { value, representation: 'storage' } });

/**
 * Writes the test data of the E2E-FLOW-CONF-02 spec: edits the body of one page, adds a footer comment, creates a
 * page with a label, and removes what the run created. Every call names one page ID or one space; the spec decides
 * which pages it may touch.
 *
 * Uses the Confluence Cloud REST API (v1, `/rest/api/content`). `confluenceUrl` includes the `/wiki` context path.
 */
export class ConfluenceWriter {
  private readonly client: AtlassianClient;
  private readonly baseUrl: string;

  constructor(request: APIRequestContext, baseUrl: string = config.atlassian.confluenceUrl) {
    this.client = new AtlassianClient(request);
    this.baseUrl = baseUrl.replace(/\/$/, '');
  }

  /** Title, version and storage body of one page. */
  async getPage(id: string): Promise<StoredPage> {
    const response = await this.client.get(`${this.baseUrl}/rest/api/content/${encodeURIComponent(id)}`, {
      expand: 'version,body.storage'
    });
    const page = await this.client.json<{ id: string; title: string; version: { number: number }; body: { storage: { value: string } } }>(
      response,
      `Confluence page ${id}`
    );
    return { id: String(page.id), title: page.title, version: page.version.number, storage: page.body.storage.value };
  }

  /**
   * Replaces the body of one page. Confluence needs the next version number, so the current version is read first.
   * The title stays as it is.
   */
  async updatePageBody(id: string, storage: string): Promise<void> {
    const current = await this.getPage(id);
    const response = await this.client.put(`${this.baseUrl}/rest/api/content/${encodeURIComponent(id)}`, {
      id,
      type: 'page',
      title: current.title,
      version: { number: current.version + 1 },
      body: storageBody(storage)
    });
    await this.client.json(response, `update page ${id}`);
  }

  /** Adds a footer comment to one page and returns the comment id. */
  async addComment(pageId: string, storage: string): Promise<string> {
    const response = await this.client.post(`${this.baseUrl}/rest/api/content`, {
      type: 'comment',
      container: { id: pageId, type: 'page' },
      body: storageBody(storage)
    });
    const comment = await this.client.json<{ id: string }>(response, `add comment to page ${pageId}`);
    return String(comment.id);
  }

  /** Creates a page under `parentId` in `spaceKey` and returns its id. */
  async createPage(input: { spaceKey: string; title: string; parentId: string; storage: string }): Promise<string> {
    const response = await this.client.post(`${this.baseUrl}/rest/api/content`, {
      type: 'page',
      title: input.title,
      space: { key: input.spaceKey },
      ancestors: [{ id: input.parentId }],
      body: storageBody(input.storage)
    });
    const page = await this.client.json<{ id: string }>(response, `create page "${input.title}"`);
    return String(page.id);
  }

  /** Adds a global label to one page. A label is what the connection's include_labels filter reads. */
  async addLabel(pageId: string, name: string): Promise<void> {
    const response = await this.client.post(`${this.baseUrl}/rest/api/content/${encodeURIComponent(pageId)}/label`, [
      { prefix: 'global', name }
    ]);
    await this.client.json(response, `add label ${name} to page ${pageId}`);
  }

  /** Removes a global label from one page. The page itself stays; the connection no longer ingests it. */
  async removeLabel(pageId: string, name: string): Promise<void> {
    const response = await this.client.delete(
      `${this.baseUrl}/rest/api/content/${encodeURIComponent(pageId)}/label/${encodeURIComponent(name)}`
    );
    if (!response.ok()) throw new Error(`remove label ${name} from page ${pageId} failed with HTTP ${response.status()}`);
  }

  /** Deletes one page or one comment (both use the content endpoint). Used only for what the run created. */
  async deleteContent(id: string): Promise<void> {
    const response = await this.client.delete(`${this.baseUrl}/rest/api/content/${encodeURIComponent(id)}`);
    if (!response.ok()) throw new Error(`delete content ${id} failed with HTTP ${response.status()}`);
  }
}
