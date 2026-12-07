/* global document, fetch */

function formatPercent(value, total) {
  return total ? `${((value / total) * 100).toFixed(1)}%` : '0%';
}

async function loadDashboard() {
  const response = await fetch('/api/groups', { cache: 'no-store' });
  const data = await response.json();
  const groups = data.groups || [];
  const cases = groups.flatMap((group) => group.testCases);
  const automated = cases.filter((testCase) => testCase.automated).length;
  const skipped = cases.filter((testCase) => !testCase.automated).length;
  const failed = cases.filter((testCase) => Object.values(testCase.lastResult || {}).some((result) => result.status === 'failed')).length;
  document.getElementById('kpis').innerHTML = [
    ['Total test cases', cases.length, `Across ${groups.length} folders`],
    ['Automation coverage', `${automated}/${cases.length}`, `${formatPercent(automated, cases.length)} automated`],
    ['Not yet automated', skipped, 'Source skip/fixme declarations'],
    ['Failing test cases', failed, failed ? 'Review failed runs' : 'No recorded failures']
  ].map(([label, value, sub]) => `<article class="kpi"><div class="label">${label}</div><div class="value">${value}</div><div class="sub">${sub}</div></article>`).join('');
  document.getElementById('coverage').innerHTML = groups.map((group) => {
    const total = group.testCases.length;
    const count = group.testCases.filter((testCase) => testCase.automated).length;
    return `<div class="coverage-row"><div>${group.groupName}</div><div class="coverage-track"><div class="coverage-fill" style="width:${total ? (count / total) * 100 : 0}%"></div></div><div class="coverage-count">${count}/${total}</div></div>`;
  }).join('');
  document.getElementById('updated').textContent = `Live catalog: ${data.source} · ${new Date().toLocaleString()}`;
}

loadDashboard().catch((error) => { document.getElementById('updated').textContent = `Unable to load dashboard: ${error.message}`; });
