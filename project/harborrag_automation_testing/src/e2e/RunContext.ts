import path from 'node:path';
import { loadJsonState, saveJsonState } from '../utils/json-state';

/**
 * Shared plumbing of the multi-step E2E specs (Jira 1352/1353, Confluence 1364).
 *
 * One run = one run id = one state file. Playwright restarts the worker after any failed test, which resets module
 * state, so the run id is set once in the main process (inherited by every worker) and the state is kept in a
 * file under test-results/. Later steps then still see what step 2 created.
 */

/** Local time of `date` as `yyyymmdd_hhmmss`, e.g. `20261210_100608` (underscore: safe in tenant and file names). */
export function formatRunId(date: Date): string {
  const pad = (n: number) => String(n).padStart(2, '0');
  const day = String(date.getFullYear()) + pad(date.getMonth() + 1) + pad(date.getDate());
  const time = pad(date.getHours()) + pad(date.getMinutes()) + pad(date.getSeconds());
  return `${day}_${time}`;
}

/** The id of this run. Set once; every worker and every spec of the process sees the same value. */
export function runIdOfProcess(): string {
  process.env.HARBORRAG_E2E_RUN_ID ??= formatRunId(new Date());
  return process.env.HARBORRAG_E2E_RUN_ID;
}

export type RunContext<T> = {
  runId: string;
  stateFile: string;
  /** The live state object: mutate it, then call `save()`. */
  state: T;
  save: () => void;
};

/**
 * Loads (or creates) the state of the current run.
 * @param name   file prefix, e.g. `e2e-jira-1352` gives `test-results/e2e-jira-1352-<run id>.json`
 * @param create builds a fresh state from the run id when no state file exists yet
 */
export function createRunContext<T>(name: string, create: (runId: string) => T): RunContext<T> {
  const runId = runIdOfProcess();
  const stateFile = path.resolve('test-results', `${name}-${runId}.json`);
  const state = loadJsonState<T>(stateFile, () => create(runId));
  return { runId, stateFile, state, save: () => saveJsonState(stateFile, state) };
}

/** Returns `value`, or throws `message` when an earlier step has not stored it, so a later step never runs on nothing. */
export function requireStored<T>(value: T | undefined | null, message: string): T {
  if (value === undefined || value === null) throw new Error(message);
  return value;
}
