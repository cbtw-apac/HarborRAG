/* global __dirname, process, URL, console */

const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');
const crypto = require('node:crypto');

const PROJECT_ROOT = path.resolve(__dirname, '..');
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
      /\btest(?:\.(skip|fixme|fail|only))?\s*\(\s*(['"`])(.+?)\2\s*,\s*(?:async\b|function\b|\()/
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
      displayId: caseId || 'TEST',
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
      group.testCases.push({ ...testCase, e2e, lastResult: previousResult });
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
  const args = [cli, 'test', ...files, `--project=${project}`, '--workers=1'];
  if (grep && !dynamicSelected) args.push('--grep', grep);
  const env = { ...process.env, FALKOR_ENABLED: process.env.FALKOR_ENABLED || 'false' };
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
    const results = loadResults();
    for (const testCase of selected) {
      results[testCase.caseKey] = { DEV: { status: run.status, lastRun: new Date().toISOString(), note: `Run ${runId}` } };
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
    if (req.method === 'GET') return sendFile(res, path.join(PUBLIC_ROOT, url.pathname === '/' ? 'index.html' : url.pathname));
    return json(res, 404, { error: 'Not found.' });
  } catch (error) { return json(res, 500, { error: error.message }); }
});

if (require.main === module) server.listen(PORT, '127.0.0.1', () => console.log(`Test Runner UI: http://localhost:${PORT}`));
module.exports = { server, loadCatalog, parseTestDeclarations, walk };
