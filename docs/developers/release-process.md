# Release Process

This page is for maintainers who publish HarborRAG packages to PyPI. Contributors do not need
it; the pull-request path is in [Contributing](../../CONTRIBUTING.md).

A release moves the workspace and its seven public packages to one version: you prepare the version bump on a branch,
merge it, then publish from `main`. `release.py` drives both halves. Release only from a
reviewed, clean commit.

## 1. Pass the full local gate

Install every package with every extra, then run each command listed under
[Quality gates](../../CONTRIBUTING.md#quality-gates):

```bash
uv sync --all-packages --all-extras
```

## 2. Prepare release metadata on a branch

Add the new version's section to [`CHANGELOG.md`](../../CHANGELOG.md) first; preparation
stops when that section is missing. Then run the preparation command. It asks for
confirmation, then changes the package versions, the internal dependency pins, the
TypeScript client version in `clients/typescript/package.json` and `package-lock.json`, the
PyPI classifiers, and `uv.lock`. The classifiers change for a prerelease version or when you
pass `--development-status`; pass `stable` for the first final release after a prerelease. The
command never commits, pushes, tags or publishes:

```bash
uv run python release.py --dry-run --bump patch --verbose
uv run python release.py --bump patch --verbose
```

`--bump` takes `major`, `minor`, `patch` or `beta`; `--version` sets an explicit version
instead. `uv run python release.py --help` lists every option.

The bump rewrites `uv.lock`, so run the [Quality gates](../../CONTRIBUTING.md#quality-gates)
again, then open a pull request and review the changes.

### Version formats

Python distributions use [PEP 440](https://peps.python.org/pep-0440/) versions. The release
command accepts a friendly value such as `2.0.0-alpha` and normalizes it to `2.0.0a1`. Built
distributions and package tags use the PEP 440 form; the TypeScript client in
[`clients/typescript`](../../clients/typescript) uses the [SemVer](https://semver.org/)
equivalent, `2.0.0-alpha.1`.

## 3. Publish from a clean `main`

After the release commit is merged and every required workflow has passed on that exact
commit:

```bash
git switch main
git pull --ff-only
git status --short
uv run python release.py --publish --dry-run --verbose
uv run python release.py --publish --verbose
```

Publishing changes no repository files. Before it does anything, it checks that:

- the worktree is clean and on `main`, with `main` up to date and no unpushed commits;
- Quality Gates, Test and Coverage, API Contract and Container Images passed on the
  `main` push for the current commit;
- every package has the same version;
- the changelog has a section for that version;
- no release tag for that version points at a different commit;
- `GITHUB_TOKEN` or `GH_TOKEN` holds a token authorized for this repository.

After you confirm, it creates and pushes one annotated tag per package, named
`<package-name>-v<version>`, and creates a GitHub release for each tag. Each release starts
`.github/workflows/publish.yml`. The workflow independently checks the four push runs
on the tagged commit. It compares the tag, package version, prerelease flag and built archive
metadata, then installs the wheel with its workspace dependencies in a clean environment.
For seven days, the verification job can reuse dependency wheels from the successful
`main` test run for the same commit. If the artifact is unavailable, it rebuilds the
workspace wheels. It always builds and tests the package being published.
Only the publishing job has OIDC access. It downloads the verified wheel and source archive
from the same run and uploads both to PyPI. Verification requests 35 days of artifact
retention to cover the environment approval window, subject to repository limits.

The CLI finishes when the GitHub releases are ready. Confirm each package's upload in
[Publish Packages to PyPI](https://github.com/cbtw-apac/HarborRAG/actions/workflows/publish.yml).
If a check fails, inspect that package's run and correct the cause before retrying.
Rerun the failed jobs in GitHub Actions. If the verified files have expired, rerun
verification as well. Running the CLI again does not republish existing releases.

After the `harborrag-v<version>` package is published successfully, the publishing
workflow calls `.github/workflows/docs-dispatch.yml` to notify the documentation-site
repository. That repository builds and deploys the site. A failed verification or
publication sends no release notification.

## 4. First publication of a package name

Before the first PyPI publication of a package name, register a pending
[Trusted Publisher](https://docs.pypi.org/trusted-publishers/) for it on PyPI. HarborRAG
needs one per public package: `harborrag-core`, `harborrag-adapters`, `harborrag-engine`,
`harborrag-runtime`, `harborrag-app`, `harborrag-mcp-server` and `harborrag`, each with
these claims:

| Claim | Value |
| --- | --- |
| owner | `cbtw-apac` |
| repository | `HarborRAG` |
| workflow | `publish.yml` |
| environment | `pypi-publish`, unless the `PYPI_ENVIRONMENT` repository variable names another environment, configured the same way in GitHub and PyPI |

Pending publishers are PyPI account configuration. This repository does not create them, and
they do not reserve a package name until its first successful publication.

## Related

- [Contributing](../../CONTRIBUTING.md): the pull-request path and quality gates.
- [Open-Source Publication Guidelines](publication-guidelines.md): what may appear in public
  docs.
- [Testing](testing/README.md): the test suite the release depends on.
- [Deployed ingestion smoke](../../packages/harborrag-runtime/tests/runtime_ingestion/smoke/README.md):
  the manual end-to-end check against a running stack.
