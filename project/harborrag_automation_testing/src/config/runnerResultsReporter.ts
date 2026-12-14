import fs from 'node:fs';
import path from 'node:path';
import type { FullResult, Reporter, TestCase, TestResult } from '@playwright/test/reporter';

/**
 * Writes the outcome of every test to test-runner-ui/results.json, so runs started from a terminal
 * show up in the Test Runner UI and dashboard the same way as runs started from the UI.
 *
 * Runs started from the UI pass their own `--reporter` flag, which replaces this list, so the
 * runner does not write twice.
 *
 * Keys match the runner: "<spec path from project root>:<line>", with the same bug rules:
 * known-bug annotations plus bugs attached by hand in test-runner-ui/known-bugs.json.
 */

const PROJECT_ROOT = path.resolve(__dirname, '..', '..');
const RESULTS_FILE = path.join(PROJECT_ROOT, 'test-runner-ui', 'results.json');
const KNOWN_BUGS_FILE = path.join(PROJECT_ROOT, 'test-runner-ui', 'known-bugs.json');
const BUG_KEY = /^[A-Z][A-Z0-9]*-[1-9]\d*$/;

type Entry = { status: string; lastRun: string; note: string; bugTickets?: string[] };

function readJson(file: string): Record<string, any> {
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch {
    return {};
  }
}

function caseKeyOf(test: TestCase): string {
  const relative = path.relative(PROJECT_ROOT, test.location.file).split(path.sep).join('/');
  return `${relative}:${test.location.line}`;
}

function bugKeysOf(test: TestCase, knownBugs: Record<string, string[]>): string[] {
  const fromAnnotations = test.annotations
    .filter((annotation) => annotation.type === 'known-bug')
    .flatMap((annotation) => String(annotation.description || '').split(','))
    .map((key) => key.trim())
    .filter((key) => BUG_KEY.test(key));
  const manual = knownBugs[`${path.relative(PROJECT_ROOT, test.location.file).split(path.sep).join('/')}::${test.title}`] || [];
  return [...new Set([...fromAnnotations, ...manual])].sort();
}

function statusOf(test: TestCase): 'passed' | 'failed' | 'skipped' {
  const outcome = test.outcome();
  if (outcome === 'skipped') return 'skipped';
  if (outcome === 'unexpected') return 'failed';
  return 'passed';
}

export default class RunnerResultsReporter implements Reporter {
  private readonly outcomes = new Map<string, { test: TestCase; result: TestResult }>();
  private readonly runId = new Date().toISOString();

  onTestEnd(test: TestCase, result: TestResult): void {
    this.outcomes.set(caseKeyOf(test), { test, result });
  }

  onEnd(_result: FullResult): void {
    if (this.outcomes.size === 0) return;
    const knownBugs = readJson(KNOWN_BUGS_FILE) as Record<string, string[]>;
    const results = readJson(RESULTS_FILE);

    for (const [caseKey, { test }] of this.outcomes) {
      const status = statusOf(test);
      const entry: Entry = { status, lastRun: new Date().toISOString(), note: `CLI run ${this.runId}` };
      if (status === 'failed') {
        const keys = bugKeysOf(test, knownBugs);
        if (keys.length) entry.bugTickets = keys;
      }
      results[caseKey] = { DEV: entry };
    }

    fs.writeFileSync(RESULTS_FILE, JSON.stringify(results, null, 2));
  }
}
