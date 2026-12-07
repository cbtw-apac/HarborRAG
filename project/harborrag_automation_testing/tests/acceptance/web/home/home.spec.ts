import { expect, test } from '../../../../src/fixtures/TestFixtures';

test.describe('Home page', () => {
  test('loads main application content', async ({ homePage }) => {
    await homePage.goto();

    await expect(homePage.getMainContent()).toBeVisible();
  });
});
