import path from 'node:path';
import { defineConfig, devices } from '@playwright/test';
import { config } from './src/config/env';

// Run artifacts go to test-reports/unmanaged in this folder (override with HARBORRAG_RUN_DIR).
const RUN_DIR = process.env.HARBORRAG_RUN_DIR || path.resolve(__dirname, 'test-reports', 'unmanaged');
const jiraBaseUrl = (process.env.HARBORRAG_V2_JIRA_URL ?? '').replace(/\/$/, '');

export default defineConfig({
  testDir: './tests/acceptance',
  outputDir: path.join(RUN_DIR, 'playwright-output'),
  fullyParallel: true,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 2 : 0,
  workers: process.env.CI ? 2 : undefined,
  timeout: 30_000,
  expect: {
    timeout: 5_000
  },
  reporter: [
    ['list'],
    ['html', { outputFolder: path.join(RUN_DIR, 'playwright-report'), open: 'never' }],
    [
      'allure-playwright',
      {
        detail: false,
        resultsDir: path.join(RUN_DIR, 'allure-results'),
        links: {
          issue: { urlTemplate: `${jiraBaseUrl}/browse/%s` },
          tms: { urlTemplate: `${jiraBaseUrl}/browse/%s` }
        }
      }
    ],
    // Writes test-runner-ui/results.json, which the Test Runner UI and its dashboard read.
    ['./src/config/runnerResultsReporter.ts']
  ],
  use: {
    baseURL: config.baseUrl,
    headless: config.headless,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: 'retain-on-failure'
  },
  projects: [
    {
      name: 'web',
      testMatch: /web\/.*\.spec\.ts/,
      use: {
        ...devices['Desktop Chrome'],
        baseURL: config.baseUrl
      }
    },
    {
      name: 'api',
      testMatch: /api\/.*\.spec\.ts/,
      use: {
        baseURL: config.apiBaseUrl
      }
    }
  ]
});
