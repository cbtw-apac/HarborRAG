import { config } from '../../../../src/config/env';
import { expect, test } from '../../../../src/fixtures/TestFixtures';

test.describe('Login', () => {
  test.beforeEach(async ({ loginPage }) => {
    await loginPage.goto();
  });

  test('allows a valid user to log in', async ({ loginPage, page }) => {
    test.skip(!config.username || !config.password, 'USERNAME and PASSWORD are required.');

    if (!config.username || !config.password) {
      return;
    }

    await loginPage.login(config.username, config.password);

    await expect(page).toHaveURL(/dashboard|home/i);
  });

  test('rejects invalid credentials', async ({ loginPage }) => {
    await loginPage.login('invalid-user', 'invalid-password');

    await expect(loginPage.getValidationMessage()).toBeVisible();
  });

  test('shows validation when required fields are empty', async ({ loginPage }) => {
    await loginPage.submitEmptyForm();

    await expect(loginPage.getValidationMessage()).toBeVisible();
  });
});
