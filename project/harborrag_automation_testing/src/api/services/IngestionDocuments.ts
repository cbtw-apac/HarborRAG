import { expect, type APIRequestContext } from '@playwright/test';
import { call } from '../clients/V2ApiClient';
import { expectMatchesSchema } from '../contract/OpenApiContract';

const INGESTIONS = '/v1/admin/ingestions';

export type IngestionDocument = { document_ref: string; document_id: string; status: string; stage: string };

/** Refs of the documents processed by one run (status succeeded), sorted. Unchanged documents are not processed. */
export function processedRefs(documents: IngestionDocument[]): string[] {
  return documents
    .filter((doc) => doc.status === 'succeeded')
    .map((doc) => doc.document_ref)
    .sort();
}

/** Walks every page of one ingestion's documents (cursor pagination) for the given tenant, optionally filtered by status. */
export async function listAllIngestionDocuments(
  request: APIRequestContext,
  tenant: string,
  ingestionId: string,
  status?: 'all' | 'succeeded' | 'skipped' | 'failed'
): Promise<IngestionDocument[]> {
  const items: IngestionDocument[] = [];
  let cursor: string | null = null;
  for (let page = 0; page < 50; page++) {
    const query: Record<string, string | number> = { limit: 100 };
    if (status) query.status = status;
    if (cursor) query.cursor = cursor;
    const response = await call(request, 'GET', `${INGESTIONS}/${ingestionId}/documents`, {
      caller: 'admin',
      headers: { 'X-Tenant-Id': tenant },
      query
    });
    expect(response.status()).toBe(200);
    const body = (await response.json()) as { items: IngestionDocument[]; next_cursor: string | null };
    await expectMatchesSchema(body, 'IngestionDocumentPage');
    items.push(...body.items);
    cursor = body.next_cursor;
    if (!cursor) break;
  }
  return items;
}
