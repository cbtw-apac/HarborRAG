import type { APIResponse } from '@playwright/test';
import { BaseApiClient } from '../clients/BaseApiClient';

export class HealthService extends BaseApiClient {
  async getHealth(): Promise<APIResponse> {
    // Liveness route from the backend OpenAPI spec (/healthz; /readyz is the readiness probe).
    return this.get('/healthz', { auth: 'none' });
  }
}
