/* global document, fetch */

const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char]);

function formatPercent(value, total) {
  return total ? `${((value / total) * 100).toFixed(1)}%` : '0%';
}

/**
 * Coverage units. An E2E spec file is one unit (automated if any of its tests is automated).
 * Every other test declaration is one unit.
 */
function coverageUnits(testCases) {
  const e2e = new Map();
  const others = [];
  for (const testCase of testCases) {
    if (testCase.e2e) {
      const unit = e2e.get(testCase.file) || { file: testCase.file, automated: false };
      unit.automated = unit.automated || testCase.automated;
      e2e.set(testCase.file, unit);
    } else {
      others.push(testCase);
    }
  }
  return { e2e: [...e2e.values()], others };
}

function countAutomated(units) {
  return units.filter((unit) => unit.automated).length;
}

/** Overall status of a test over its recorded runs: failed if any environment failed, else the first recorded status. */
function statusOf(testCase) {
  const results = Object.values(testCase.lastResult || {}).filter(Boolean);
  if (!results.length) return null;
  if (results.some((result) => result.status === 'failed')) return 'failed';
  return results[0].status || 'unknown';
}

function knownBugsOf(testCase) {
  const tickets = new Map();
  for (const result of Object.values(testCase.lastResult || {})) {
    if (result?.status !== 'failed') continue;
    for (const ticket of result.bugTickets || []) tickets.set(ticket.key, ticket);
  }
  return [...tickets.values()];
}

function lastRunOf(testCase) {
  const times = Object.values(testCase.lastResult || {}).map((result) => result?.lastRun).filter(Boolean).sort();
  return times.length ? new Date(times[times.length - 1]).toLocaleString() : '—';
}

function bugLinkHtml(ticket) {
  return ticket.url
    ? `<a class="tc-bug-ticket-link" href="${escapeHtml(ticket.url)}" target="_blank" rel="noopener">${escapeHtml(ticket.key)}</a>`
    : escapeHtml(ticket.key);
}

function resultsTableHtml(cases) {
  const order = { failed: 0, passed: 1 };
  const rows = cases
    .map((testCase) => ({ testCase, status: statusOf(testCase) }))
    .filter((row) => row.status)
    .sort((a, b) => (order[a.status] ?? 2) - (order[b.status] ?? 2));
  if (!rows.length) return '<p class="dashboard-note">No recorded test runs yet. Run tests from the Test Runner UI to see results here.</p>';
  const body = rows.map(({ testCase, status }) => {
    const bugs = knownBugsOf(testCase);
    const bugCell = status === 'failed'
      ? (bugs.length ? bugs.map(bugLinkHtml).join(', ') : 'No known bug')
      : '—';
    return `<tr class="${status === 'failed' ? 'failed' : ''}"><td>${escapeHtml(testCase.displayId)}</td><td>${escapeHtml(testCase.title)}</td><td><code>${escapeHtml(testCase.file)}:${testCase.line}</code></td><td><span class="tc-badge tc-badge-${escapeHtml(status)}">${escapeHtml(status.toUpperCase())}</span></td><td>${escapeHtml(lastRunOf(testCase))}</td><td>${bugCell}</td></tr>`;
  }).join('');
  return `<table><thead><tr><th>Test ID</th><th>Title</th><th>Source</th><th>Status</th><th>Last run</th><th>Known bug</th></tr></thead><tbody>${body}</tbody></table>`;
}

/** E2E test cases: one per spec file. Its status and bugs combine the steps (test declarations) of that file. */
function e2eSpecsOf(cases) {
  const byFile = new Map();
  for (const testCase of cases) {
    if (!byFile.has(testCase.file)) byFile.set(testCase.file, []);
    byFile.get(testCase.file).push(testCase);
  }
  return [...byFile.entries()].map(([file, steps]) => {
    const base = file.split('/').pop().replace(/\.spec\.ts$/, '');
    const match = base.match(/^(HARBORRAG-\d+)-(.*)$/);
    const id = match ? match[1] : base;
    const name = match ? match[2].replace(/-/g, ' ').replace(/^./, (char) => char.toUpperCase()) : base;
    const stepStatuses = steps.map(statusOf);
    const recorded = stepStatuses.filter(Boolean);
    let status = null;
    if (recorded.length) {
      if (recorded.includes('failed')) status = 'failed';
      else if (recorded.every((item) => item === 'passed')) status = 'passed';
      else status = 'mixed';
    }
    const bugs = new Map();
    for (const step of steps) for (const ticket of knownBugsOf(step)) bugs.set(ticket.key, ticket);
    const lastRuns = steps.flatMap((step) => Object.values(step.lastResult || {}).map((result) => result?.lastRun)).filter(Boolean).sort();
    return {
      file,
      id,
      name,
      status,
      passedSteps: stepStatuses.filter((item) => item === 'passed').length,
      totalSteps: steps.length,
      lastRun: lastRuns.length ? new Date(lastRuns[lastRuns.length - 1]).toLocaleString() : '—',
      bugs: [...bugs.values()]
    };
  });
}

function e2eTableHtml(cases) {
  const order = { failed: 0, mixed: 1, passed: 2 };
  const specs = e2eSpecsOf(cases).filter((spec) => spec.status).sort((a, b) => (order[a.status] ?? 3) - (order[b.status] ?? 3));
  if (!specs.length) return '<p class="dashboard-note">No recorded test runs yet. Run tests from the Test Runner UI to see results here.</p>';
  const badgeClass = { failed: 'failed', passed: 'passed', mixed: 'skipped' };
  const body = specs.map((spec) => {
    const bugCell = spec.status === 'failed'
      ? (spec.bugs.length ? spec.bugs.map(bugLinkHtml).join(', ') : 'No known bug')
      : '—';
    return `<tr class="${spec.status === 'failed' ? 'failed' : ''}"><td>${escapeHtml(spec.id)}</td><td>${escapeHtml(spec.name)}</td><td><code>${escapeHtml(spec.file)}</code></td><td>${spec.passedSteps}/${spec.totalSteps}</td><td><span class="tc-badge tc-badge-${badgeClass[spec.status]}">${escapeHtml(spec.status.toUpperCase())}</span></td><td>${escapeHtml(spec.lastRun)}</td><td>${bugCell}</td></tr>`;
  }).join('');
  return `<table><thead><tr><th>Test case</th><th>Name</th><th>Spec file</th><th>Steps passed</th><th>Status</th><th>Last run</th><th>Known bug</th></tr></thead><tbody>${body}</tbody></table>`;
}

/** One section (E2E or other): its own KPIs, coverage by folder and results table. */
function sectionHtml({ title, note, isE2e, groups }) {
  const include = (testCase) => Boolean(testCase.e2e) === isE2e;
  const cases = groups.flatMap((group) => group.testCases).filter(include);
  const units = coverageUnits(cases);
  const allUnits = [...units.e2e, ...units.others];
  const automated = countAutomated(allUnits);
  const statuses = cases.map(statusOf);
  const passed = statuses.filter((status) => status === 'passed').length;
  const failed = statuses.filter((status) => status === 'failed').length;
  const bugKeys = new Set(cases.flatMap((testCase) => knownBugsOf(testCase).map((ticket) => ticket.key)));
  const kpis = [
    ['Automation coverage', `${automated}/${allUnits.length}`, `${formatPercent(automated, allUnits.length)} automated`, 'tone-info'],
    ['Passed', passed, 'Tests with a passing last run', 'tone-pass'],
    ['Failing', failed, failed ? 'Tests with a failing last run' : 'No recorded failures', failed ? 'tone-fail' : 'tone-pass'],
    ['Known bugs linked', bugKeys.size, bugKeys.size ? [...bugKeys].join(', ') : 'None linked to failed runs', 'tone-warn']
  ];
  const kpiHtml = kpis.map(([label, value, sub, tone]) => `<article class="kpi ${tone}"><div class="label">${escapeHtml(label)}</div><div class="value">${escapeHtml(value)}</div><div class="sub">${escapeHtml(sub)}</div></article>`).join('');

  const coverageRows = groups.map((group) => {
    const groupCases = group.testCases.filter(include);
    if (!groupCases.length) return '';
    const groupUnits = coverageUnits(groupCases);
    const groupAll = [...groupUnits.e2e, ...groupUnits.others];
    const count = countAutomated(groupAll);
    return `<div class="coverage-row"><div>${escapeHtml(group.groupName)}</div><div class="coverage-track"><div class="coverage-fill" style="width:${groupAll.length ? (count / groupAll.length) * 100 : 0}%"></div></div><div class="coverage-count">${count}/${groupAll.length}</div></div>`;
  }).join('');

  return `<section class="dashboard-panel"><h2>${escapeHtml(title)}</h2><p class="dashboard-note">${escapeHtml(note)}</p>`
    + `<div class="kpi-row">${kpiHtml}</div>`
    + `<h3>Coverage by folder</h3>${coverageRows || '<p class="dashboard-note">No tests in this section.</p>'}`
    + `<h3>${isE2e ? 'Test cases (one per spec file)' : 'Test results and known bugs'}</h3>${isE2e ? e2eTableHtml(cases) : resultsTableHtml(cases)}</section>`;
}

async function loadDashboard() {
  const response = await fetch('/api/groups', { cache: 'no-store' });
  const data = await response.json();
  const groups = data.groups || [];
  const cases = groups.flatMap((group) => group.testCases);
  const { e2e, others } = coverageUnits(cases);
  const e2eAutomated = countAutomated(e2e);
  const otherAutomated = countAutomated(others);
  const totalUnits = e2e.length + others.length;
  const totalAutomated = e2eAutomated + otherAutomated;
  const statuses = cases.map(statusOf);
  const passed = statuses.filter((status) => status === 'passed').length;
  const failed = statuses.filter((status) => status === 'failed').length;
  const bugKeys = new Set(cases.flatMap((testCase) => knownBugsOf(testCase).map((ticket) => ticket.key)));
  document.getElementById('kpis').innerHTML = [
    ['E2E coverage', `${e2eAutomated}/${e2e.length}`, `${formatPercent(e2eAutomated, e2e.length)} automated · 1 spec file = 1 test case`, 'tone-info'],
    ['Other tests coverage', `${otherAutomated}/${others.length}`, `${formatPercent(otherAutomated, others.length)} automated · 1 declaration = 1 test`, 'tone-info'],
    ['Total automation', `${totalAutomated}/${totalUnits}`, `${formatPercent(totalAutomated, totalUnits)} automated`, 'tone-total'],
    ['Passed', passed, 'Tests with a passing last run', 'tone-pass'],
    ['Failing', failed, failed ? 'Tests with a failing last run' : 'No recorded failures', failed ? 'tone-fail' : 'tone-pass'],
    ['Known bugs linked', bugKeys.size, bugKeys.size ? [...bugKeys].join(', ') : 'None linked to failed runs', 'tone-warn']
  ].map(([label, value, sub, tone = '']) => `<article class="kpi ${tone}"><div class="label">${escapeHtml(label)}</div><div class="value">${escapeHtml(value)}</div><div class="sub">${escapeHtml(sub)}</div></article>`).join('');
  document.getElementById('sections').innerHTML = [
    sectionHtml({
      title: 'E2E flows',
      note: 'One spec file = one test case. Each file is a full flow across services.',
      isE2e: true,
      groups
    }),
    sectionHtml({
      title: 'Other tests',
      note: 'One test declaration = one test: API, web and smoke tests.',
      isE2e: false,
      groups
    })
  ].join('');
  document.getElementById('updated').textContent = `Live catalog: ${data.source} · ${new Date().toLocaleString()}`;
}

loadDashboard().catch((error) => { document.getElementById('updated').textContent = `Unable to load dashboard: ${error.message}`; });
