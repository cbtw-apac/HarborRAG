import { test as base, request as playwrightRequest, type APIRequestContext, type APIResponse, type TestInfo } from '@playwright/test';
import path from 'node:path';
import { allure } from 'allure-playwright';
import { config } from '../config/env';

/**
 * API evidence: every request made through a logged context is attached to the running test
 * as one JSON file (method, url, status, request body, response body). Secrets are redacted.
 *
 * Use `test` from this file instead of '@playwright/test' so the `request` fixture is logged,
 * and `newEvidenceContext()` instead of `request.newContext()` for extra contexts.
 */

const LOGGED_METHODS = new Set(['get', 'post', 'put', 'delete', 'patch', 'head', 'fetch']);
const SECRET_KEY = /token|secret|password|passwd|authorization|api[_-]?key|apikey|credential/i;
const MAX_BODY_CHARS = 1_000_000;

const stepCounters = new WeakMap<object, number>();

function redact(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(redact);
  if (value && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, SECRET_KEY.test(key) ? '[REDACTED]' : redact(item)])
    );
  }
  return value;
}

function parseBody(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

function truncate(text: string): string {
  return text.length > MAX_BODY_CHARS ? `${text.slice(0, MAX_BODY_CHARS)}\n[truncated at ${MAX_BODY_CHARS} characters]` : text;
}

async function attachEvidence(method: string, url: string, options: Record<string, unknown> | undefined, response: APIResponse): Promise<void> {
  let info: TestInfo;
  try {
    info = base.info();
  } catch {
    return; // Outside a running test or hook: nothing to attach to.
  }

  const step = (stepCounters.get(info) ?? 0) + 1;
  stepCounters.set(info, step);

  let responseBody: unknown;
  try {
    responseBody = redact(parseBody(await response.text()));
  } catch (error) {
    responseBody = `[unreadable response body: ${(error as Error).message}]`;
  }

  const requestBody = options?.data ?? options?.form ?? options?.multipart ?? null;
  const record = {
    step,
    method: method.toUpperCase(),
    url,
    status: response.status(),
    requestBody: redact(requestBody),
    responseBody
  };
  const name = `${String(step).padStart(3, '0')} ${method.toUpperCase()} ${url} -> ${response.status()}`;
  await info.attach(name, { body: Buffer.from(truncate(JSON.stringify(record, null, 2))), contentType: 'application/json' });
}

/** Wraps a request context so every call is attached to the running test. */
export function withEvidence(context: APIRequestContext): APIRequestContext {
  return new Proxy(context, {
    get(target, prop) {
      const value = Reflect.get(target, prop, target) as unknown;
      if (typeof value !== 'function') return value;
      if (typeof prop === 'string' && LOGGED_METHODS.has(prop)) {
        return async (url: string, options?: Record<string, unknown>) => {
          const response = await (value as (...args: unknown[]) => Promise<APIResponse>).call(target, url, options);
          const method = prop === 'fetch' ? String(options?.method ?? 'GET') : prop;
          await attachEvidence(method, url, options, response);
          return response;
        };
      }
      return value.bind(target);
    }
  });
}

/** Replacement for `request.newContext()` in specs: the same context, with its calls attached to the test. */
export async function newEvidenceContext(): Promise<APIRequestContext> {
  return withEvidence(await playwrightRequest.newContext());
}

export const test = base.extend<{ request: APIRequestContext; allureLabels: void }>({
  request: async ({ playwright }, use) => {
    const context = await playwright.request.newContext({ baseURL: config.apiBaseUrl });
    await use(withEvidence(context));
    await context.dispose();
  },
  // Feature = the connector folder ("E2E Confluence connector"), story = ticket and flow name
  // ("HARBORRAG-1364 Confluence ingestion"), so Allure's "Features by stories" groups them readably.
  // eslint-disable-next-line no-empty-pattern
  allureLabels: [async ({}, use, testInfo) => {
    const capitalize = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);
    const folder = path.basename(path.dirname(testInfo.file));
    const base = path.basename(testInfo.file).replace(/\.spec\.ts$/, '');
    const match = base.match(/^(HARBORRAG-\d+)-(.*)$/);
    await allure.feature(`E2E ${capitalize(folder)} connector`);
    await allure.story(match ? `${match[1]} ${capitalize(match[2].replace(/-/g, ' '))}` : base);
    await use();
  }, { auto: true }]
});

export { expect, type APIRequestContext } from '@playwright/test';
