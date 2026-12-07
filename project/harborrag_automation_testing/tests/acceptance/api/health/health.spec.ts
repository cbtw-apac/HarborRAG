import { expect, test } from '../../../../src/fixtures/TestFixtures';

test.describe('Health API', () => {
  test('returns a successful health response', async ({ healthService }) => {
    const response = await healthService.getHealth();

    expect(response.ok()).toBeTruthy();
  });
});
