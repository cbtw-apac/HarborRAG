import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { config } from './env';

/**
 * Runs once before each Playwright run:
 * - clears the Allure results folder, so the report only shows the current run;
 * - writes environment.properties, which Allure shows in its Environment panel.
 * Secrets are never written here.
 */
export default async function allureGlobalSetup(): Promise<void> {
  const projectRoot = path.resolve(__dirname, '..', '..');
  const runDir = process.env.HARBORRAG_RUN_DIR || path.join(projectRoot, 'test-reports', 'unmanaged');
  const resultsDir = path.join(runDir, 'allure-results');

  fs.rmSync(resultsDir, { recursive: true, force: true });
  fs.mkdirSync(resultsDir, { recursive: true });

  const properties = {
    Project: 'HarborRAG automation testing',
    Suite: process.env.PLAYWRIGHT_PROJECT || 'all projects',
    'API base URL': config.apiBaseUrl,
    'Web base URL': config.baseUrl || 'not set',
    'Node version': process.version,
    OS: `${os.type()} ${os.release()} (${os.arch()})`,
    Host: os.hostname(),
    'Run started': new Date().toISOString()
  };
  const lines = Object.entries(properties).map(([key, value]) => `${key}=${String(value).replace(/\n/g, ' ')}`);
  fs.writeFileSync(path.join(resultsDir, 'environment.properties'), `${lines.join('\n')}\n`);
}
