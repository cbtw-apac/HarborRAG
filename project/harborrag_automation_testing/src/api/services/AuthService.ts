import type { APIResponse } from '@playwright/test';
import { BaseApiClient } from '../clients/BaseApiClient';
import type { LoginRequest } from '../models/AuthModels';

export class AuthService extends BaseApiClient {
  async login(payload: LoginRequest): Promise<APIResponse> {
    return this.post('/auth/login', { data: payload });
  }
}
