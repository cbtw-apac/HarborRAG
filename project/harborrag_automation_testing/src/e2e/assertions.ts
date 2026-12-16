import { expect, type APIResponse } from '@playwright/test';

/** True for a string with text in it (not empty, not only spaces). */
export const isFilled = (value: unknown): boolean => typeof value === 'string' && value.trim() !== '';

/**
 * The keyword must not appear in any attachment chunk (used for the unsupported .yml).
 * `findHits` is source specific (Jira and Confluence name their attachment chunks differently), so each spec passes
 * its own; the assertion and its message are shared.
 */
export function expectNoAttachmentChunkWith(
  hits: unknown[],
  keyword: string,
  options: { soft?: boolean } = {}
): void {
  const check = options.soft ? expect.soft : expect;
  check(hits, `unsupported keyword ${keyword} must not appear in any attachment chunk`).toEqual([]);
}

/**
 * Asserts the shared error envelope from HARBORRAG-1348 AC1:
 * `{error: {code, message, details, trace_id}}` with a 32-hex trace id that
 * equals the `X-Trace-Id` response header. Returns the parsed body.
 */
// Error bodies are dynamic JSON (details shape varies by error), so the parsed body stays loosely typed.
/* eslint-disable @typescript-eslint/no-explicit-any */
export async function expectError(response: APIResponse, status: number, code: string): Promise<any> {
  expect(response.status()).toBe(status);
  const body = await response.json();
  expect(body, 'FastAPI default {"detail": ...} must never appear').not.toHaveProperty('detail');
  expect(body.error).toBeTruthy();
  expect(body.error.code).toBe(code);
  expect(typeof body.error.message).toBe('string');
  expect(body.error.trace_id).toMatch(/^[0-9a-f]{32}$/);
  expect(response.headers()['x-trace-id']).toBe(body.error.trace_id);
  return body;
}
/* eslint-enable @typescript-eslint/no-explicit-any */

/**
 * Shape check for 4xx/5xx bodies used by the connections service. Throws (not `expect`) so it can run outside an
 * assertion context.
 */
export function expectErrorBody(body: unknown, expectedStatus: number): void {
  if (!body || typeof body !== 'object') {
    throw new Error(`Expected a structured error body for HTTP ${expectedStatus}.`);
  }

  const error = (body as Record<string, unknown>).error;
  if (!error || typeof error !== 'object') {
    throw new Error(
      `Expected body.error for HTTP ${expectedStatus}, received ${JSON.stringify(body)}.`
    );
  }

  const record = error as Record<string, unknown>;
  if (typeof record.code !== 'string' || typeof record.message !== 'string') {
    throw new Error(`Expected error.code and error.message for HTTP ${expectedStatus}.`);
  }

  if (typeof record.trace_id !== 'string' || record.trace_id.length === 0) {
    throw new Error(`Expected a non-empty error.trace_id for HTTP ${expectedStatus}.`);
  }
}

/**
 * Asserts a control call (pause, resume, cancel) was refused with 409 invalid_state and the given message.
 * The message must match exactly, unless `exact` is false, in which case it must contain the message.
 */
export async function expectRefusedState(
  response: APIResponse,
  message: string,
  options: { exact?: boolean } = {}
): Promise<void> {
  const body = await expectError(response, 409, 'invalid_state');
  if (options.exact === false) {
    expect(body.error.message, 'refusal message').toContain(message);
  } else {
    expect(body.error.message, 'refusal message').toBe(message);
  }
}
