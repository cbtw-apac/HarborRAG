import { sleep } from './sleep';

/**
 * Calls `read` until `done` accepts its value. Returns that value, or throws with the last value once `timeoutMs` has
 * passed. Errors thrown by `read` propagate: pass a `read` that returns a sentinel instead when a failure is expected.
 */
export async function pollUntil<T>(
  read: () => Promise<T>,
  done: (value: T) => boolean,
  timeoutMs: number,
  intervalMs: number,
  what: string
): Promise<T> {
  const deadline = Date.now() + timeoutMs;
  let value = await read();
  while (!done(value)) {
    if (Date.now() >= deadline) {
      throw new Error(`${what} not reached after ${timeoutMs} ms; last value: ${(JSON.stringify(value) ?? String(value)).slice(0, 400)}`);
    }
    await sleep(intervalMs);
    value = await read();
  }
  return value;
}
