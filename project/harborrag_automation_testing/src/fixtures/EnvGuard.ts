import { test } from '@playwright/test';
import { config, missingEnv } from '../config/env';

/**
 * Skips the running test (or hook) when any of the given environment variables is not set, and names the missing
 * ones in the skip message. On CI a missing variable fails the run instead, so a pipeline never goes green by skipping.
 * Call it inside a test, a beforeEach or a beforeAll.
 */
export function skipIfEnvMissing(...names: string[]): void {
  const missing = missingEnv(...names);
  if (missing.length === 0) return;

  const message = `${missing.join(', ')} not set in .env`;
  if (config.isCI) throw new Error(`${message}; it must be set on CI`);
  test.skip(true, message);
}
