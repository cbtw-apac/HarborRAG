/* global __dirname, process, URL, console */

const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');
const crypto = require('node:crypto');
const os = require('node:os');

const PROJECT_ROOT = path.resolve(__dirname, '..');
// Same loader as the Playwright config: HARBORRAG_V2_JIRA_URL is read from .env for the bug links.
require('dotenv').config({ path: path.join(PROJECT_ROOT, '.env') });
const TEST_ROOT = path.join(PROJECT_ROOT, 'tests', 'acceptance');
const PUBLIC_ROOT = path.join(__dirname, 'public');
const TRACKING_FILE = path.join(__dirname, 'results.json');
const PORT = Number(process.env.TEST_RUNNER_PORT || 4545);
const runs = new Map();
let activeRunId = null;

function loadResults() {
  try { return JSON.parse(fs.readFileSync(TRACKING_FILE, 'utf8')); } catch { return {}; }
}

function saveResults(results) {
  fs.writeFileSync(TRACKING_FILE, JSON.stringify(results, null, 2));
}

function walk(directory) {
  return fs.readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const fullPath = path.join(directory, entry.name);
    if (entry.isDirectory()) return walk(fullPath);
    return entry.isFile() && entry.name.endsWith('.spec.ts') ? [fullPath] : [];
  });
}

function relativePath(filePath) {
  return path.relative(PROJECT_ROOT, filePath).split(path.sep).join('/');
}

function folderLabel(folder) {
  return folder
    .split('/')
    .map((part) => part.replace(/[-_]/g, ' ').replace(/\b\w/g, (letter) => letter.toUpperCase()))
    .join(' / ');
}

function escapeRegExp(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function extractCaseId(title) {
  return title.match(/HARBORRAG-\d+(?:\/HARBORRAG-\d+)*/)?.[0] || null;
}

const BUG_KEY = /^[A-Z][A-Z0-9]*-[1-9]\d*$/;

/** Jira keys of a test's known-bug annotations, e.g. annotations: [{ type: 'known-bug', description: 'HARBORRAG-1608' }]. */
function knownBugKeys(annotations = []) {
  const keys = annotations
    .filter((annotation) => annotation.type === 'known-bug')
    .flatMap((annotation) => String(annotation.description || '').split(','))
    .map((key) => key.trim())
    .filter((key) => BUG_KEY.test(key));
  return [...new Set(keys)].sort();
}

function bugLinks(keys = []) {
  const base = (process.env.HARBORRAG_V2_JIRA_URL || '').replace(/\/$/, '');
  return keys.map((key) => ({ key, url: base ? `${base}/browse/${key}` : null }));
}

/** Bugs attached by hand in known-bugs.json, keyed by spec file and test title so they survive line shifts. */
const KNOWN_BUGS_FILE = path.join(__dirname, 'known-bugs.json');

function loadKnownBugs() {
  try { return JSON.parse(fs.readFileSync(KNOWN_BUGS_FILE, 'utf8')); } catch { return {}; }
}

function saveKnownBugs(knownBugs) {
  fs.writeFileSync(KNOWN_BUGS_FILE, JSON.stringify(knownBugs, null, 2));
}

function bugKeyOf(testCase) {
  return `${testCase.file}::${testCase.title}`;
}

function manualBugKeys(testCase, knownBugs = loadKnownBugs()) {
  return knownBugs[bugKeyOf(testCase)] || [];
}

/** Links for the failed results: bugs from the run's annotations plus the ones attached by hand. */
function withBugLinks(lastResult, manualKeys = []) {
  if (!lastResult) return lastResult;
  return Object.fromEntries(
    Object.entries(lastResult).map(([env, result]) => {
      if (!result || result.status !== 'failed') return [env, result];
      const keys = [...new Set([...(result.bugTickets || []), ...manualKeys])];
      return [env, { ...result, bugTickets: bugLinks(keys) }];
    })
  );
}

/** Outcome of each test of one run, keyed like the catalog (file:line), read from Playwright's JSON report. */
function readRunOutcomes(reportFile) {
  const outcomes = new Map();
  let report;
  try {
    report = JSON.parse(fs.readFileSync(reportFile, 'utf8'));
  } catch {
    return outcomes;
  } finally {
    fs.rmSync(reportFile, { force: true });
  }
  const rootDir = report.config?.rootDir || PROJECT_ROOT;
  const visit = (suite, inheritedFile) => {
    const suiteFile = suite.file ? path.resolve(rootDir, suite.file) : inheritedFile;
    for (const spec of suite.specs || []) {
      const file = spec.file ? path.resolve(rootDir, spec.file) : suiteFile;
      for (const test of spec.tests || []) {
        const status = test.status === 'unexpected' ? 'failed' : test.status === 'skipped' ? 'skipped' : 'passed';
        outcomes.set(`${relativePath(file)}:${spec.line}`, { status, knownBugs: knownBugKeys(test.annotations) });
      }
    }
    for (const child of suite.suites || []) visit(child, suiteFile);
  };
  for (const suite of report.suites || []) visit(suite, null);
  return outcomes;
}

/** Test ID shown in the UI: the ticket key in the title, else the ticket of the file name with the step number of the title. */
function displayIdFor(title, file, caseId) {
  if (caseId) return caseId;
  const ticket = path.basename(file).match(/HARBORRAG-\d+/)?.[0];
  const step = title.match(/^Step\s+(\d+[a-z]?)\b/i)?.[1];
  if (ticket && step) return `${ticket} · Step ${step}`;
  return ticket || 'TEST';
}

function parseTestDeclarations(source, file) {
  const lines = source.split(/\r?\n/);
  let suite = 'Unnamed suite';
  const cases = [];

  lines.forEach((line, index) => {
    const describeMatch = line.match(/test\.describe\s*\(\s*(['"`])(.+?)\1/);
    if (describeMatch) suite = describeMatch[2];

    // A test declaration has a title followed by a callback. This ignores
    // conditional test.skip(...) calls inside test bodies.
    const testMatch = line.match(
      /\btest(?:\.(skip|fixme|fail|only))?\s*\(\s*(['"`])(.+?)\2\s*,\s*(?:\{[^\n]*\}\s*,\s*)?(?:async\b|function\b|\()/
    );
    if (!testMatch) return;

    const modifier = testMatch[1] || null;
    const title = testMatch[3];
    const lineNumber = index + 1;
    const fileKey = `${relativePath(file)}:${lineNumber}`;
    const caseId = extractCaseId(title);
    const sourceSkipped = modifier === 'skip' || modifier === 'fixme';
    const dynamicTitle = title.includes('${');

    cases.push({
      caseKey: fileKey,
      caseId: caseId || fileKey,
      displayId: displayIdFor(title, file, caseId),
      title: dynamicTitle ? `${title} (runtime-generated title)` : title,
      suite,
      file: relativePath(file),
      line: lineNumber,
      modifier,
      sourceSkipped,
      dynamicTitle,
      automated: !sourceSkipped,
      executionEnabled: !sourceSkipped,
      status: sourceSkipped ? 'source-skipped' : 'automated',
      statusReason: sourceSkipped
        ? `Declared with test.${modifier} in the source file.`
        : dynamicTitle
          ? 'Generated title: selecting this item runs the containing spec file.'
          : 'Discovered from the Playwright test declaration.'
    });
  });

  return cases;
}

function loadCatalog() {
  const results = loadResults();
  const knownBugs = loadKnownBugs();
  const groups = new Map();

  for (const file of walk(TEST_ROOT).sort()) {
    const relativeFile = relativePath(file);
    const folder = path.posix.dirname(relativeFile);
    const stack = folder.split('/')[2] === 'web' ? 'web' : 'api';
    const groupId = folder.replace(/\//g, '-');
    if (!groups.has(groupId)) {
      groups.set(groupId, {
        groupId,
        groupName: folderLabel(folder),
        folder,
        tab: stack.toUpperCase(),
        stack,
        sourceTestCases: folder,
        files: [],
        testCases: []
      });
    }

    const group = groups.get(groupId);
    group.files.push(relativeFile);
    const source = fs.readFileSync(file, 'utf8');
    // An E2E flow is any spec under an `e2e` folder (used by the "Show only E2E flows" filter).
    const e2e = /(^|\/)e2e(\/|$)/.test(relativeFile);
    for (const testCase of parseTestDeclarations(source, file)) {
      const previousResult = results[testCase.caseKey] || results[testCase.caseId];
      const manualBugs = manualBugKeys(testCase, knownBugs);
      group.testCases.push({ ...testCase, e2e, manualBugs, lastResult: withBugLinks(previousResult, manualBugs) });
    }
  }

  return {
    source: 'tests/acceptance/**/*.spec.ts',
    executionPolicy: { unexpectedProcessFailure: 'preserve-last-executed-result' },
    groups: [...groups.values()].filter((group) => group.testCases.length)
  };
}

function json(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(body));
}

function sendFile(res, filePath) {
  if (!filePath.startsWith(PUBLIC_ROOT + path.sep) || !fs.existsSync(filePath)) return json(res, 404, { error: 'Not found.' });
  const contentType = filePath.endsWith('.html')
    ? 'text/html; charset=utf-8'
    : filePath.endsWith('.css')
      ? 'text/css; charset=utf-8'
      : 'text/javascript; charset=utf-8';
  res.writeHead(200, { 'Content-Type': contentType, 'Cache-Control': 'no-store' });
  fs.createReadStream(filePath).pipe(res);
}

function body(req) {
  return new Promise((resolve, reject) => {
    let raw = '';
    req.on('data', (chunk) => {
      raw += chunk;
      if (raw.length > 1_000_000) reject(new Error('Request body too large.'));
    });
    req.on('end', () => {
      try { resolve(raw ? JSON.parse(raw) : {}); } catch { reject(new Error('Invalid JSON body.')); }
    });
    req.on('error', reject);
  });
}

function summaryFrom(output, selectedCount, status) {
  const count = (word) => Number(output.match(new RegExp(`(\\d+) ${word}`))?.[1] || 0);
  return {
    total: selectedCount,
    passed: count('passed') || (status === 'passed' ? selectedCount : 0),
    failed: count('failed') || (status === 'failed' ? selectedCount : 0),
    skipped: count('skipped'),
    blocked: 0,
    notRun: 0
  };
}

function startRun(selected, res) {
  const runId = `${Date.now()}-${crypto.randomUUID().slice(0, 8)}`;
  const run = { status: 'running', log: [], clients: new Set(), output: '', summary: null, child: null };
  runs.set(runId, run);
  activeRunId = runId;

  const files = [...new Set(selected.map((testCase) => testCase.file))];
  const dynamicSelected = selected.some((testCase) => testCase.dynamicTitle);
  const selectors = selected
    .filter((testCase) => !testCase.dynamicTitle)
    .map((testCase) => testCase.title)
    .filter(Boolean);
  const grep = selectors.length ? selectors.map(escapeRegExp).join('|') : null;
  const stack = selected[0].file.split('/')[2] === 'web' ? 'web' : 'api';
  const project = stack === 'web' ? 'web' : 'api';
  const cli = path.join(PROJECT_ROOT, 'node_modules', '@playwright', 'test', 'cli.js');
  const args = [cli, 'test', ...files, `--project=${project}`, '--workers=1', '--reporter=list,json'];
  if (grep && !dynamicSelected) args.push('--grep', grep);
  const reportFile = path.join(os.tmpdir(), `harborrag-run-${runId}.json`);
  const env = { ...process.env, FALKOR_ENABLED: process.env.FALKOR_ENABLED || 'false', PLAYWRIGHT_JSON_OUTPUT_NAME: reportFile };
  let child;
  try {
    child = spawn(process.execPath, args, { cwd: PROJECT_ROOT, env, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
  } catch (error) {
    run.status = 'failed';
    run.summary = summaryFrom(`[runner-error] ${error.message}`, selected.length, run.status);
    if (activeRunId === runId) activeRunId = null;
    return json(res, 500, { error: `Could not start Playwright: ${error.message}` });
  }
  run.child = child;

  const append = (chunk) => {
    const text = chunk.toString('utf8');
    run.output += text;
    for (const line of text.split(/\r?\n/)) {
      if (!line) continue;
      run.log.push(line);
      for (const client of run.clients) client.write(`event: log\ndata: ${JSON.stringify({ line })}\n\n`);
    }
  };
  child.stdout.on('data', append);
  child.stderr.on('data', append);
  child.on('error', (error) => { run.status = 'failed'; append(`[runner-error] ${error.message}`); });
  child.on('close', (code) => {
    run.status = run.status === 'stopping' ? 'stopped' : code === 0 ? 'passed' : 'failed';
    run.summary = summaryFrom(run.output, selected.length, run.status);
    const outcomes = readRunOutcomes(reportFile);
    const results = loadResults();
    const knownBugs = loadKnownBugs();
    for (const testCase of selected) {
      const outcome = outcomes.get(testCase.caseKey);
      const status = outcome ? outcome.status : run.status;
      const entry = { status, lastRun: new Date().toISOString(), note: `Run ${runId}` };
      if (status === 'failed') {
        const keys = [...new Set([...(outcome?.knownBugs || []), ...manualBugKeys(testCase, knownBugs)])];
        if (keys.length) entry.bugTickets = keys;
      }
      results[testCase.caseKey] = { DEV: entry };
    }
    saveResults(results);
    const done = { status: run.status, summary: run.summary, runId };
    for (const client of run.clients) {
      client.write(`event: done\ndata: ${JSON.stringify(done)}\n\n`);
      client.end();
    }
    run.clients.clear();
    if (activeRunId === runId) activeRunId = null;
  });
  json(res, 200, { runId, files, project, dynamicSelected });
}

const server = http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, `http://${req.headers.host || 'localhost'}`);
    if (req.method === 'GET' && url.pathname === '/api/config') return json(res, 200, { envs: ['DEV'], defaultEnv: 'DEV', source: 'tests/acceptance/**/*.spec.ts' });
    if (req.method === 'GET' && url.pathname === '/api/groups') return json(res, 200, loadCatalog());
    if (req.method === 'POST' && url.pathname === '/api/run') {
      if (activeRunId) return json(res, 409, { error: 'A run is already active.' });
      const request = await body(req);
      const catalog = loadCatalog();
      const allCases = catalog.groups.flatMap((group) => group.testCases);
      const selectedKeys = [...new Set(Array.isArray(request.caseKeys) ? request.caseKeys : [])];
      const selected = selectedKeys.map((key) => allCases.find((testCase) => testCase.caseKey === key));
      if (!selected.length || selected.some((testCase) => !testCase || !testCase.executionEnabled)) return json(res, 400, { error: 'Select at least one non-skipped test declaration.' });
      const stacks = new Set(selected.map((testCase) => testCase.file.split('/')[2]));
      if (stacks.size > 1) return json(res, 400, { error: 'Run API and Web tests separately.' });
      return startRun(selected, res);
    }
    const eventMatch = url.pathname.match(/^\/api\/run\/([^/]+)\/events$/);
    if (req.method === 'GET' && eventMatch) {
      const run = runs.get(eventMatch[1]);
      if (!run) return json(res, 404, { error: 'Run not found.' });
      res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache', Connection: 'keep-alive' });
      for (const line of run.log) res.write(`event: log\ndata: ${JSON.stringify({ line })}\n\n`);
      if (run.status !== 'running' && run.status !== 'stopping') {
        res.write(`event: done\ndata: ${JSON.stringify({ status: run.status, summary: run.summary, runId: eventMatch[1] })}\n\n`);
        return res.end();
      }
      run.clients.add(res);
      req.on('close', () => run.clients.delete(res));
      return undefined;
    }
    const stopMatch = url.pathname.match(/^\/api\/run\/([^/]+)\/stop$/);
    if (req.method === 'POST' && stopMatch) {
      const run = runs.get(stopMatch[1]);
      if (!run) return json(res, 404, { error: 'Run not found.' });
      if (run.status === 'running') { run.status = 'stopping'; run.child.kill(); }
      return json(res, 200, { ok: true });
    }
    if (url.pathname === '/api/known-bugs' && req.method === 'GET') return json(res, 200, loadKnownBugs());
    if (url.pathname === '/api/known-bugs' && req.method === 'POST') {
      const request = await body(req);
      const testCase = loadCatalog().groups.flatMap((group) => group.testCases).find((item) => item.caseKey === request.caseKey);
      if (!testCase) return json(res, 404, { error: 'Test not found.' });
      const keys = [...new Set((Array.isArray(request.keys) ? request.keys : []).map((key) => String(key).trim().toUpperCase()).filter(Boolean))];
      const invalid = keys.filter((key) => !BUG_KEY.test(key));
      if (invalid.length) return json(res, 400, { error: `Invalid bug key: ${invalid.join(', ')}` });
      const knownBugs = loadKnownBugs();
      if (keys.length) knownBugs[bugKeyOf(testCase)] = keys;
      else delete knownBugs[bugKeyOf(testCase)];
      saveKnownBugs(knownBugs);
      return json(res, 200, { keys });
    }
    if (req.method === 'GET') return sendFile(res, path.join(PUBLIC_ROOT, url.pathname === '/' ? 'index.html' : url.pathname));
    return json(res, 404, { error: 'Not found.' });
  } catch (error) { return json(res, 500, { error: error.message }); }
});

if (require.main === module) server.listen(PORT, '127.0.0.1', () => console.log(`Test Runner UI: http://localhost:${PORT}`));
module.exports = { server, loadCatalog, parseTestDeclarations, walk, readRunOutcomes, knownBugKeys };
