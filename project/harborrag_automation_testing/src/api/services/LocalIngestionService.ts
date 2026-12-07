import type { APIRequestContext, APIResponse } from '@playwright/test';
import { config } from '../../config/env';

export const localIngestionPayload = (tenant: string) => ({
  connection_id: config.localIngestion.connectionId,
  tenant,
  source_scope_id: tenant,
  mode: 'incremental'
});

export const createLocalIngestion = (
  request: APIRequestContext,
  tenant: string
): Promise<APIResponse> =>
  request.post('/v1/ingestions', {
    data: localIngestionPayload(tenant)
  });

export const localTenant = (): string =>
  `HARBORRAG-AUTO-LOCAL-${Math.floor(Math.random() * 10_000_000_000)
    .toString()
    .padStart(10, '0')}`;
