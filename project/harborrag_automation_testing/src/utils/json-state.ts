import fs from 'node:fs';
import path from 'node:path';

/** Reads a JSON state file, or builds a fresh state with `create` when the file does not exist yet. */
export function loadJsonState<T>(stateFile: string, create: () => T): T {
  if (fs.existsSync(stateFile)) return JSON.parse(fs.readFileSync(stateFile, 'utf8')) as T;
  return create();
}

/** Writes a JSON state file, creating its folder (test-results/) if needed. */
export function saveJsonState<T>(stateFile: string, state: T): void {
  fs.mkdirSync(path.dirname(stateFile), { recursive: true });
  fs.writeFileSync(stateFile, JSON.stringify(state, null, 2));
}
