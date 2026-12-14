import { sleep } from './sleep';

/**
 * Polls `check` until it returns true, or throws after `limitMs`. Use it when a write is not visible at once, for
 * example Confluence search lagging behind an edit.
 */
export async function waitUntil(description: string, check: () => Promise<boolean>, limitMs = 180_000, intervalMs = 5_000): Promise<void> {
  const deadline = Date.now() + limitMs;
  while (!(await check())) {
    if (Date.now() > deadline) throw new Error(`${description} is not visible after ${limitMs} ms`);
    await sleep(intervalMs);
  }
}
