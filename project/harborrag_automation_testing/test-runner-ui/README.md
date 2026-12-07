# HarborRAG Test Runner UI

This local UI scans `tests/**/*.spec.ts`, groups test cases by their real
folder, shows source skips, and runs selected declarations through the matching
Playwright project.

From the repository root:

```powershell
npm run test:runner
```

Open <http://localhost:4545>.

The runner uses `--workers=1` to avoid local API capacity/rate-limit spikes.
API and Web tests must be run separately. Tests declared with `test.skip` or
`test.fixme` remain visible but are not selectable.
