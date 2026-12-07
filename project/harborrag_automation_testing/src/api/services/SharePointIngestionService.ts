import type { APIRequestContext, APIResponse } from '@playwright/test';
import { config } from '../../config/env';

export type SharePointIngestionPayload = {
  connection_id: string;
  tenant: string;
  source_scope_id: string;
  mode: string;
};

export const sharePointTenant = (): string =>
  `HARBORRAG-AUTO-SHAREPOINT-${Math.floor(Math.random() * 10_000_000_000)
    .toString()
    .padStart(10, '0')}`;

export const sharePointIngestionPayload = (): SharePointIngestionPayload => {
  const tenant = sharePointTenant();

  return {
    connection_id: config.sharepoint.connectionId!,
    tenant,
    source_scope_id: tenant,
    mode: config.sharepoint.mode
  };
};

export const createSharePointIngestion = (
  request: APIRequestContext,
  payload: Partial<SharePointIngestionPayload> = {}
): Promise<APIResponse> =>
  request.post('/v1/ingestions', {
    data: { ...sharePointIngestionPayload(), ...payload }
  });

