import { expect, test } from '../../../../src/fixtures/TestFixtures';
import { config } from '../../../../src/config/env';
import { createInvalidLoginPayload, createLoginPayload } from '../../../../src/data/factories/auth/LoginPayloads';

test.describe('Authentication API', () => {
  test('logs in with valid credentials', async ({ authService }) => {
    test.skip(!config.username || !config.password, 'USERNAME and PASSWORD are required.');

    if (!config.username || !config.password) {
      return;
    }

    const response = await authService.login(
      createLoginPayload({
        username: config.username,
        password: config.password
      })
    );

    expect(response.ok()).toBeTruthy();
  });

  test('rejects invalid credentials', async ({ authService }) => {
    const response = await authService.login(createInvalidLoginPayload());

    expect(response.status()).toBeGreaterThanOrEqual(400);
  });

  test('rejects malformed login requests', async ({ authService }) => {
    const response = await authService.login(
      createLoginPayload({
        username: '',
        password: ''
      })
    );

    expect(response.status()).toBeGreaterThanOrEqual(400);
  });
});
