import type { APIResponse } from '@playwright/test';
import { expect, request } from '@playwright/test';
import Ajv2020 from 'ajv/dist/2020';
import addFormats from 'ajv-formats';
import { config } from '../../config/env';
import { expectError } from '../../e2e/assertions';

/**
 * Response checks against the live OpenAPI document (/openapi.json) served by the backend.
 * The schemas in components.schemas are the contract, so the tests validate bodies with them
 * instead of hand-written field lists.
 */

type OpenApiDocument = { components: { schemas: Record<string, unknown> } };
export type ErrorEnvelope = {
  error: { code: string; message: string; details: unknown; trace_id: string };
};

let validatorPromise: Promise<Ajv2020> | undefined;

async function loadValidator(): Promise<Ajv2020> {
  validatorPromise ??= (async () => {
    const context = await request.newContext({ baseURL: config.apiBaseUrl });
    let document: OpenApiDocument;
    try {
      const response = await context.get('/openapi.json');
      if (!response.ok()) throw new Error(`GET /openapi.json returned ${response.status()}`);
      document = (await response.json()) as OpenApiDocument;
    } finally {
      await context.dispose();
    }

    // strict: false because OpenAPI adds keywords (title, description, examples) that JSON Schema ignores.
    const ajv = new Ajv2020({ strict: false, allErrors: true });
    addFormats(ajv);
    ajv.addSchema(document, 'openapi');
    return ajv;
  })();
  return validatorPromise;
}

/** Asserts that `value` matches components.schemas[name] in the live OpenAPI document. */
export async function expectMatchesSchema(value: unknown, name: string): Promise<void> {
  const ajv = await loadValidator();
  const validate = ajv.getSchema(`openapi#/components/schemas/${name}`);
  if (!validate) throw new Error(`Schema ${name} is not in /openapi.json`);
  const valid = validate(value);
  expect(
    valid,
    `${name} does not match the OpenAPI schema:\n${ajv.errorsText(validate.errors, { separator: '\n' })}\nbody: ${JSON.stringify(value)}`
  ).toBe(true);
}

/**
 * A message a client can show or log: a real sentence, with no stack trace, Python traceback,
 * exception class name or source path leaking out. The wording itself is not pinned (the spec
 * says it may change), but these shapes must never appear.
 */
export function expectReadableMessage(message: unknown): void {
  expect(typeof message).toBe('string');
  const text = message as string;
  expect(text.trim().length, 'message must not be empty').toBeGreaterThanOrEqual(8);
  expect(text, 'message must not leak internals').not.toMatch(
    /traceback|exception|stack trace|\.py\b|\bat\s+\S+:\d+|NoneType|object has no attribute|sqlalchemy|asyncpg|psycopg/i
  );
}

/** 422 details: one entry per failing field, each with the field name and the issue. */
export function expectValidationDetails(details: unknown, expectedFields: string[]): void {
  expect(Array.isArray(details), 'details must be an array for 422').toBe(true);
  const items = details as Array<{ field?: unknown; issue?: unknown }>;
  for (const item of items) {
    expect(typeof item.field, 'each detail needs a string field').toBe('string');
    expect(typeof item.issue, 'each detail needs a string issue').toBe('string');
  }
  const fields = items.map((item) => item.field);
  for (const field of expectedFields) {
    expect(fields, `details must name the field ${field}`).toContain(field);
  }
}

/**
 * A single named field in details, as the 422 reference_not_found and mode_unavailable errors return it:
 * `{ "field": "project_ids" }`. The field must be one of `expectedFields`.
 */
export function expectNamedField(details: unknown, expectedFields: string[]): void {
  expect(details, `details must be an object naming one of ${expectedFields.join(', ')}`).toMatchObject({
    field: expect.any(String)
  });
  expect(expectedFields, 'details must name the failing field').toContain((details as { field: string }).field);
}

/**
 * Error response check: status, error code and trace id (expectError), then the Error envelope
 * schema, a readable message, the message wording (messagePattern, when given), and the details
 * shape for the code: a list of `{field, issue}` for validation_error, `{field}` for any other code
 * that names a field (reference_not_found, mode_unavailable). Codes like not_found have null details,
 * which the schema already allows, so nothing more is checked for them.
 *
 * messagePattern holds the words the message must say (for example /not found/i for a 404). It
 * matches the observed wording, not the full sentence, so a small rewording does not break it.
 */
export async function expectApiError(
  response: APIResponse,
  status: number,
  code: string,
  validationFields: string[] = [],
  messagePattern?: RegExp
): Promise<ErrorEnvelope> {
  const body = (await expectError(response, status, code)) as ErrorEnvelope;
  await expectMatchesSchema(body, 'Error');
  expectReadableMessage(body.error.message);
  if (messagePattern) {
    expect(body.error.message, `message must say what went wrong (${status})`).toMatch(messagePattern);
  }
  if (code === 'validation_error') {
    expectValidationDetails(body.error.details, validationFields);
  } else if (validationFields.length > 0) {
    expectNamedField(body.error.details, validationFields);
  }
  return body;
}
