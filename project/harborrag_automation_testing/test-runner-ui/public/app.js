/* global document, fetch, EventSource, window, Event */

const groupsEl = document.getElementById('groups');
const tabsEl = document.getElementById('tabs');
const refreshBtn = document.getElementById('refresh-btn');
const filterNotAutomated = document.getElementById('filter-not-automated');
const filterE2e = document.getElementById('filter-e2e-only');
const filterFailed = document.getElementById('filter-failed-only');
const runPanel = document.getElementById('run-panel');
const runCollapseToggle = document.getElementById('run-collapse-toggle');
const runTitle = document.getElementById('run-title');
const runStatus = document.getElementById('run-status');
const runLog = document.getElementById('run-log');
const runSummary = document.getElementById('run-summary');
const stopBtn = document.getElementById('stop-btn');
const envToggle = document.getElementById('env-toggle');
const exportPdfBtn = document.getElementById('export-pdf-btn');

let catalog;
let envs = [];
let activeTab = null;
let currentEventSource;
let currentRunId;
let isRunActive = false;

function escapeHtml(value) {
  return String(value).replace(/[&<>'"]/g, (character) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;'
  })[character]);
}

function selectedInputs() {
  return [...groupsEl.querySelectorAll('input.tc-select:checked')];
}

function updateExportButton() {
  const count = selectedInputs().length;
  exportPdfBtn.textContent = `Export PDF (${count})`;
  exportPdfBtn.disabled = count === 0;
}

function renderEnvToggle(defaultEnv) {
  envToggle.querySelectorAll('label').forEach((label) => label.remove());
  for (const env of envs) {
    const label = document.createElement('label');
    const radio = document.createElement('input');
    radio.type = 'radio';
    radio.name = 'run-env';
    radio.value = env;
    radio.checked = env === defaultEnv;
    label.append(radio, ` ${env}`);
    envToggle.append(label);
  }
}

function currentEnv() {
  return envToggle.querySelector('input[name="run-env"]:checked')?.value || envs[0] || 'DEV';
}

function resultFor(testCase) {
  return testCase.lastResult?.[currentEnv()] || testCase.lastResult?.DEV;
}

function isFailed(testCase) {
  return envs.some((env) => testCase.lastResult?.[env]?.status === 'failed');
}

function statusCell(testCase) {
  const result = resultFor(testCase);
  if (!result) return '<span class="tc-status tc-status-none">—</span>';
  return `<span class="tc-status tc-status-${escapeHtml(result.status)}">${escapeHtml(result.status)}</span>`
    + (result.lastRun ? `<span class="ts">${escapeHtml(result.lastRun)}</span>` : '');
}

function updateFilters() {
  for (const groupEl of groupsEl.querySelectorAll('.group')) {
    const hiddenByTab = activeTab && groupEl.dataset.tab !== activeTab;
    for (const row of groupEl.querySelectorAll('.tc-row')) {
      const hiddenByAutomation = filterNotAutomated.checked && !row.classList.contains('not-automated');
      const hiddenByE2e = filterE2e.checked && !row.classList.contains('e2e-flow');
      const hiddenByFailed = filterFailed.checked && !row.classList.contains('failed');
      row.hidden = Boolean(hiddenByAutomation || hiddenByE2e || hiddenByFailed);
    }
    const visibleFiles = new Set([...groupEl.querySelectorAll('.tc-row')].filter((row) => !row.hidden).map((row) => row.dataset.file));
    for (const divider of groupEl.querySelectorAll('.spec-divider')) divider.hidden = !visibleFiles.has(divider.dataset.file);
    const visibleRows = [...groupEl.querySelectorAll('.tc-row')].some((row) => !row.hidden);
    groupEl.hidden = Boolean(hiddenByTab || !visibleRows);
  }
}

function renderTabs() {
  const tabs = [...new Set(catalog.groups.map((group) => group.tab || 'Other'))];
  if (!activeTab || !tabs.includes(activeTab)) activeTab = tabs[0] || null;
  tabsEl.innerHTML = tabs.map((tab) => `<button class="tab-btn ${tab === activeTab ? 'active' : ''}" data-tab="${escapeHtml(tab)}">${escapeHtml(tab)}</button>`).join('');
  tabsEl.querySelectorAll('.tab-btn').forEach((button) => button.addEventListener('click', () => {
    activeTab = button.dataset.tab;
    renderTabs();
    updateFilters();
  }));
}

/** Known-bug links of a failed test: the Jira keys of the failed runs, as links when the base URL is known. */
function knownBugNodes(testCase) {
  if (!isFailed(testCase)) return [document.createTextNode('—')];
  const tickets = new Map();
  for (const env of envs) {
    const result = testCase.lastResult?.[env];
    if (result?.status !== 'failed') continue;
    for (const ticket of result.bugTickets || []) tickets.set(ticket.key, ticket);
  }
  if (!tickets.size) return [document.createTextNode('No known bug')];
  return [...tickets.values()].map((ticket) => {
    const link = document.createElement('a');
    link.className = 'tc-bug-ticket-link';
    link.textContent = ticket.key;
    if (ticket.url) {
      link.href = ticket.url;
      link.target = '_blank';
      link.rel = 'noopener';
    }
    return link;
  });
}

/** Attach or detach bugs by hand for a failed test; saved to known-bugs.json and kept across runs. */
function bugEditorNode(testCase) {
  const wrap = document.createElement('div');
  wrap.className = 'bug-editor';
  const error = document.createElement('div');
  error.className = 'bug-error';

  const save = async (keys) => {
    error.textContent = '';
    const response = await fetch('/api/known-bugs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ caseKey: testCase.caseKey, keys })
    });
    if (!response.ok) {
      error.textContent = (await response.json()).error || 'Save failed';
      return;
    }
    await loadGroups();
  };

  for (const key of testCase.manualBugs || []) {
    const chip = document.createElement('span');
    chip.className = 'bug-chip';
    chip.textContent = key;
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.title = `Remove ${key}`;
    remove.textContent = '×';
    remove.addEventListener('click', () => save((testCase.manualBugs || []).filter((item) => item !== key)));
    chip.append(remove);
    wrap.append(chip);
  }

  const input = document.createElement('input');
  input.type = 'text';
  input.className = 'bug-input';
  input.placeholder = 'HARBORRAG-xxxx';
  const add = document.createElement('button');
  add.type = 'button';
  add.className = 'btn bug-add';
  add.textContent = 'Attach bug';
  add.addEventListener('click', () => {
    const extra = input.value.split(',').map((item) => item.trim().toUpperCase()).filter(Boolean);
    if (!extra.length) return;
    save([...new Set([...(testCase.manualBugs || []), ...extra])]);
  });
  wrap.append(input, add, error);
  return wrap;
}

function renderGroup(group) {
  const testCases = group.testCases;
  const notAutomatedCount = testCases.filter((testCase) => !testCase.automated).length;
  const e2eCount = testCases.filter((testCase) => testCase.e2e).length;
  const failedCount = testCases.filter(isFailed).length;
  const groupEl = document.createElement('section');
  groupEl.className = 'group';
  groupEl.dataset.tab = group.tab || 'Other';
  groupEl.dataset.notAutomated = String(notAutomatedCount > 0);
  groupEl.dataset.e2e = String(e2eCount > 0);
  groupEl.dataset.failed = String(failedCount > 0);

  const header = document.createElement('div');
  header.className = 'group-header';
  header.innerHTML = `<h3>${escapeHtml(group.groupName)} <span class="group-count">${escapeHtml(group.stack)}</span></h3><span class="group-count">${testCases.filter((testCase) => testCase.automated).length}/${testCases.length} automated</span>`;

  const actions = document.createElement('div');
  actions.className = 'group-actions';
  const selectAll = document.createElement('input');
  selectAll.type = 'checkbox';
  selectAll.title = 'Select all runnable test cases in this folder';
  const selectLabel = document.createElement('label');
  selectLabel.append(selectAll, ' Select folder');
  const runButton = document.createElement('button');
  runButton.className = 'btn';
  runButton.textContent = 'Run selected (0)';
  actions.append(selectLabel, runButton);

  const tableWrap = document.createElement('div');
  tableWrap.className = 'table-wrap';
  const table = document.createElement('table');
  table.innerHTML = `<thead><tr><th></th><th>Test ID</th><th>Title</th><th>Automated</th><th>Source</th>${envs.map((env) => `<th>${escapeHtml(env)}</th>`).join('')}<th>Test Data</th><th>Known bug</th></tr></thead>`;
  const tbody = document.createElement('tbody');
  const checkboxes = [];

  function updateGroupControls() {
    const checked = checkboxes.filter((checkbox) => checkbox.checked).length;
    runButton.textContent = `Run selected (${checked})`;
    runButton.disabled = checked === 0 || isRunActive;
    selectAll.checked = checkboxes.length > 0 && checked === checkboxes.length;
    selectAll.indeterminate = checked > 0 && checked < checkboxes.length;
    updateExportButton();
  }

  let previousFile = null;
  for (const testCase of testCases) {
    if (testCase.file !== previousFile) {
      previousFile = testCase.file;
      const divider = document.createElement('tr');
      divider.className = 'spec-divider';
      divider.dataset.file = testCase.file;
      const fileCell = document.createElement('td');
      fileCell.colSpan = table.querySelectorAll('thead th').length;
      fileCell.innerHTML = `<span class="spec-name">${escapeHtml(testCase.file.split('/').pop())}</span>${testCase.e2e ? '<span class="tc-badge tc-badge-e2e">E2E</span>' : ''}<code class="spec-path">${escapeHtml(testCase.file)}</code>`;
      divider.append(fileCell);
      tbody.append(divider);
    }
    const row = document.createElement('tr');
    row.dataset.file = testCase.file;
    row.className = `tc-row${testCase.automated ? '' : ' not-automated'}${testCase.e2e ? ' e2e-flow' : ''}${isFailed(testCase) ? ' failed' : ''}`;
    const checkboxCell = document.createElement('td');
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.className = 'tc-select';
    checkbox.dataset.caseKey = testCase.caseKey;
    checkbox.disabled = !testCase.executionEnabled;
    checkbox.addEventListener('change', updateGroupControls);
    checkboxCell.append(checkbox);
    if (testCase.executionEnabled) checkboxes.push(checkbox);

    const idCell = document.createElement('td');
    idCell.className = 'i18n-key';
    idCell.textContent = testCase.displayId;
    const titleCell = document.createElement('td');
    titleCell.className = 'tc-title-cell';
    titleCell.textContent = testCase.title;
    titleCell.title = testCase.statusReason;
    const automatedCell = document.createElement('td');
    automatedCell.innerHTML = `<span class="tc-badge ${testCase.status === 'source-skipped' ? 'tc-badge-skipped' : 'tc-badge-automated'}">${testCase.status === 'source-skipped' ? 'SOURCE SKIP' : 'YES'}</span>${testCase.e2e ? '<span class="tc-badge tc-badge-e2e">E2E</span>' : ''}`;
    const sourceCell = document.createElement('td');
    sourceCell.innerHTML = `<code>${escapeHtml(testCase.file)}:${testCase.line}</code>`;
    const envCells = envs.map(() => {
      const cell = document.createElement('td');
      cell.innerHTML = statusCell(testCase);
      return cell;
    });
    const dataCell = document.createElement('td');
    dataCell.textContent = testCase.dynamicTitle ? 'Runtime-generated title' : '—';
    const bugCell = document.createElement('td');
    bugCell.className = 'tc-bug-ticket-cell';
    bugCell.append(...knownBugNodes(testCase));
    if (isFailed(testCase)) bugCell.append(bugEditorNode(testCase));
    row.append(checkboxCell, idCell, titleCell, automatedCell, sourceCell, ...envCells, dataCell, bugCell);
    tbody.append(row);
  }

  selectAll.addEventListener('change', () => {
    checkboxes.forEach((checkbox) => { checkbox.checked = selectAll.checked; });
    updateGroupControls();
  });
  runButton.addEventListener('click', () => startRun(checkboxes.filter((checkbox) => checkbox.checked).map((checkbox) => checkbox.dataset.caseKey), group));
  header.addEventListener('click', () => tableWrap.classList.toggle('collapsed'));
  table.append(table.querySelector('thead'), tbody);
  tableWrap.append(table);
  groupEl.append(header, actions, tableWrap);
  groupsEl.append(groupEl);
  updateGroupControls();
}

async function loadGroups() {
  const previous = new Set(selectedInputs().map((input) => input.dataset.caseKey));
  const response = await fetch('/api/groups', { cache: 'no-store' });
  catalog = await response.json();
  groupsEl.innerHTML = '';
  renderTabs();
  catalog.groups.forEach(renderGroup);
  for (const checkbox of groupsEl.querySelectorAll('input.tc-select')) {
    if (previous.has(checkbox.dataset.caseKey)) {
      checkbox.checked = true;
      checkbox.dispatchEvent(new Event('change'));
    }
  }
  updateFilters();
  updateExportButton();
}

function setRunStatus(status) {
  runStatus.textContent = status;
  runStatus.className = `status-badge status-${status === 'passed' ? 'passed' : status === 'running' ? 'running' : status === 'stopped' ? 'stopped' : status === 'idle' ? 'idle' : 'failed'}`;
}

async function startRun(caseKeys, group) {
  if (!caseKeys.length) return;
  isRunActive = true;
  runPanel.classList.remove('collapsed');
  runTitle.textContent = `Run — ${group.groupName} [${currentEnv()}] (${caseKeys.length} test case${caseKeys.length > 1 ? 's' : ''})`;
  setRunStatus('running');
  runSummary.classList.add('hidden');
  runSummary.textContent = '';
  runLog.textContent = '';
  stopBtn.classList.remove('hidden');
  stopBtn.disabled = false;
  [...groupsEl.querySelectorAll('button')].forEach((button) => { if (button.textContent.startsWith('Run selected')) button.disabled = true; });
  const response = await fetch('/api/run', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ caseKeys }) });
  const data = await response.json();
  if (!response.ok) {
    runLog.textContent = `[error] ${data.error}`;
    setRunStatus('failed');
    isRunActive = false;
    stopBtn.classList.add('hidden');
    return;
  }
  currentRunId = data.runId;
  subscribeToRun(data.runId);
}

function subscribeToRun(runId) {
  currentEventSource?.close();
  currentEventSource = new EventSource(`/api/run/${runId}/events`);
  currentEventSource.addEventListener('log', (event) => {
    runLog.textContent += `${JSON.parse(event.data).line}\n`;
    runLog.scrollTop = runLog.scrollHeight;
  });
  currentEventSource.addEventListener('done', async (event) => {
    const result = JSON.parse(event.data);
    setRunStatus(result.status);
    if (result.summary) {
      runSummary.textContent = `Total: ${result.summary.total} — Passed: ${result.summary.passed} — Failed: ${result.summary.failed} — Skipped: ${result.summary.skipped}`;
      runSummary.classList.remove('hidden');
    }
    stopBtn.classList.add('hidden');
    isRunActive = false;
    currentEventSource.close();
    await loadGroups();
  });
}

function exportSelectedToPdf() {
  if (!selectedInputs().length) return;
  document.body.classList.add('printing');
  for (const row of groupsEl.querySelectorAll('.tc-row')) row.classList.toggle('print-selected', row.querySelector('input.tc-select')?.checked);
  window.print();
  window.setTimeout(() => {
    document.body.classList.remove('printing');
    groupsEl.querySelectorAll('.tc-row').forEach((row) => row.classList.remove('print-selected'));
  }, 500);
}

runCollapseToggle.addEventListener('click', () => runPanel.classList.toggle('collapsed'));
stopBtn.addEventListener('click', async () => {
  if (!currentRunId) return;
  stopBtn.disabled = true;
  await fetch(`/api/run/${currentRunId}/stop`, { method: 'POST' });
});
refreshBtn.addEventListener('click', async () => {
  refreshBtn.disabled = true;
  try { await loadGroups(); } finally { refreshBtn.disabled = false; }
});
filterNotAutomated.addEventListener('change', updateFilters);
filterE2e.addEventListener('change', updateFilters);
filterFailed.addEventListener('change', updateFilters);
exportPdfBtn.addEventListener('click', exportSelectedToPdf);

(async () => {
  const response = await fetch('/api/config', { cache: 'no-store' });
  const config = await response.json();
  envs = config.envs || ['DEV'];
  renderEnvToggle(config.defaultEnv || envs[0]);
  await loadGroups();
})().catch((error) => { groupsEl.textContent = `Unable to load test cases: ${error.message}`; });
