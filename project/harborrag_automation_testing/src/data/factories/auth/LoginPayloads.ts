import type { LoginRequest } from '../../../api/models/AuthModels';

export function createLoginPayload(overrides: Partial<LoginRequest> = {}): LoginRequest {
  return {
    username: 'test-user',
    password: 'test-password',
    ...overrides
  };
}

export function createInvalidLoginPayload(): LoginRequest {
  return createLoginPayload({
    username: 'invalid-user',
    password: 'invalid-password'
  });
}
