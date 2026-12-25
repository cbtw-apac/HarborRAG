import type { APIRequestContext } from '@playwright/test';
import { config } from '../../config/env';
import { AtlassianClient } from './AtlassianClient';
import { ConfluenceService } from './ConfluenceService';
import { v2Base } from './ConfluenceV2';

/** A page as the E2E spec needs it: title, version number and the storage-format body. */
export type StoredPage = { id: string; title: string; version: number; storage: string };

/** Storage-format body of a new page, comment or edit (v2 shape). */
const storageBody = (value: string) => ({ representation: 'storage', value });

/**
 * Writes the test data of the E2E specs: edits the body of one page, adds a footer comment, creates a page with a
 * label, and removes what the run created. Every call names one page ID or one comment ID; the spec decides which
 * pages it may touch.
 *
 * Uses the Confluence Cloud REST API v2 (see ConfluenceV2.ts), except for labels: v2 has no endpoint that adds or
 * removes a label on a page, so those two calls still use v1 (`/rest/api/content/{id}/label`).
 */
export class ConfluenceWriter {
  private readonly client: AtlassianClient;
  private readonly baseUrl: string;
  private readonly service: ConfluenceService;

  constructor(request: APIRequestContext, baseUrl: string = config.atlassian.confluenceUrl) {
    this.client = new AtlassianClient(request);
    this.baseUrl = baseUrl.replace(/\/$/, '');
    this.service = new ConfluenceService(request, this.baseUrl);
  }

  /** Title, version and storage body of one page. */
  async getPage(id: string): Promise<StoredPage> {
    const page = await this.service.getPage(id, { withBody: true });
    return {
      id: String(page.id),
      title: page.title,
      version: page.version?.number ?? 0,
      storage: page.body?.storage?.value ?? ''
    };
  }

  /**
   * Replaces the body of one page. v2 needs the next version number, so the current version is read first. The title
   * stays as it is.
   */
  async updatePageBody(id: string, storage: string): Promise<void> {
    const current = await this.getPage(id);
    const response = await this.client.put(`${v2Base(this.baseUrl)}/pages/${encodeURIComponent(id)}`, {
      id,
      status: 'current',
      title: current.title,
      version: { number: current.version + 1 },
      body: storageBody(storage)
    });
    await this.client.json(response, `update page ${id}`);
  }

  /** Adds a footer comment to one page and returns the comment id. */
  async addComment(pageId: string, storage: string): Promise<string> {
    const response = await this.client.post(`${v2Base(this.baseUrl)}/footer-comments`, {
      pageId,
      body: storageBody(storage)
    });
    const comment = await this.client.json<{ id: string }>(response, `add comment to page ${pageId}`);
    return String(comment.id);
  }

  /** Creates a page under `parentId` in `spaceKey` and returns its id. */
  async createPage(input: { spaceKey: string; title: string; parentId: string; storage: string }): Promise<string> {
    const spaceId = await this.service.spaceIdOf(input.spaceKey);
    const response = await this.client.post(`${v2Base(this.baseUrl)}/pages`, {
      spaceId,
      status: 'current',
      title: input.title,
      parentId: input.parentId,
      body: storageBody(input.storage)
    });
    const page = await this.client.json<{ id: string }>(response, `create page "${input.title}"`);
    return String(page.id);
  }

  /**
   * Adds a global label to one page (v1: v2 has no label write). A label is what the connection's include_labels
   * filter reads.
   */
  async addLabel(pageId: string, name: string): Promise<void> {
    const response = await this.client.post(`${this.baseUrl}/rest/api/content/${encodeURIComponent(pageId)}/label`, [
      { prefix: 'global', name }
    ]);
    await this.client.json(response, `add label ${name} to page ${pageId}`);
  }

  /**
   * Removes a global label from one page (v1: v2 has no label write). The page itself stays; the connection no longer
   * ingests it.
   */
  async removeLabel(pageId: string, name: string): Promise<void> {
    const response = await this.client.delete(
      `${this.baseUrl}/rest/api/content/${encodeURIComponent(pageId)}/label/${encodeURIComponent(name)}`
    );
    if (!response.ok()) throw new Error(`remove label ${name} from page ${pageId} failed with HTTP ${response.status()}`);
  }

  /** Deletes one page (moves it to the trash). Used only for a page the run created. */
  async deletePage(id: string): Promise<void> {
    const response = await this.client.delete(`${v2Base(this.baseUrl)}/pages/${encodeURIComponent(id)}`);
    if (!response.ok()) throw new Error(`delete page ${id} failed with HTTP ${response.status()}`);
  }

  /** Deletes one footer comment. Used only for a comment the run created. */
  async deleteFooterComment(id: string): Promise<void> {
    const response = await this.client.delete(`${v2Base(this.baseUrl)}/footer-comments/${encodeURIComponent(id)}`);
    if (!response.ok()) throw new Error(`delete footer comment ${id} failed with HTTP ${response.status()}`);
  }
}
