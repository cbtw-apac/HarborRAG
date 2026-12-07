/** Resolves after `ms` milliseconds. Use it between polls and retries instead of repeating `new Promise(setTimeout)`. */
export function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
