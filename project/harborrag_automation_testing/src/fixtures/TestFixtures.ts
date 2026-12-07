import { test as base } from '@playwright/test';
import { AuthService } from '../api/services/AuthService';
import { HealthService } from '../api/services/HealthService';
import { ConfluenceService } from '../services/atlassian/ConfluenceService';
import { JiraService } from '../services/atlassian/JiraService';
import { TemporalService } from '../services/temporal/TemporalService';
import { PostgresService } from '../services/postgres/PostgresService';
import { HomePage } from '../ui/pages/HomePage';
import { LoginPage } from '../ui/pages/LoginPage';

type TestFixtures = {
  authService: AuthService;
  healthService: HealthService;
  jiraService: JiraService;
  confluenceService: ConfluenceService;
  temporalService: TemporalService;
  postgresService: PostgresService;
  homePage: HomePage;
  loginPage: LoginPage;
};

export const test = base.extend<TestFixtures>({
  authService: async ({ request }, use) => {
    await use(new AuthService(request));
  },
  healthService: async ({ request }, use) => {
    await use(new HealthService(request));
  },
  jiraService: async ({ request }, use) => {
    await use(new JiraService(request));
  },
  confluenceService: async ({ request }, use) => {
    await use(new ConfluenceService(request));
  },
  // Playwright requires a destructuring pattern here, even when no other fixture is used.
  // eslint-disable-next-line no-empty-pattern
  temporalService: async ({}, use) => {
    const service = new TemporalService();
    await use(service);
    await service.close();
  },
  // Closes the pool after each test that uses it.
  // eslint-disable-next-line no-empty-pattern
  postgresService: async ({}, use) => {
    const service = new PostgresService();
    await use(service);
    await service.close();
  },
  homePage: async ({ page }, use) => {
    await use(new HomePage(page));
  },
  loginPage: async ({ page }, use) => {
    await use(new LoginPage(page));
  }
});

export { expect } from '@playwright/test';
