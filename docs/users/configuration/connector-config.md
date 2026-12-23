# Connector Configuration

`config/sources/connectors.yaml` declares the data sources HarborRAG imports as
connections when the API starts for the first time. On later starts, the development
Compose API rereads the file to [refresh environment-backed settings](../connections.md#refresh-imported-connections).
Use the API or `harborrag connections` for other changes. `harborrag doctor` and the Python
loader ([Load and build](#load-and-build)) still read the file.

This page covers the file's format and each provider's options. The shipped
[`connectors.yaml`](../../../config/sources/connectors.yaml) declares local files,
Confluence, Jira and SharePoint;
[`connectors.example.yaml`](../../../config/sources/connectors.example.yaml) holds only
the local-files entry, as a starting point. Schedules for these sources are created over
HTTP with `/v1/admin/schedules`, or declared in `config/sources/schedules.yaml`
([Scheduled Ingestion](../scheduled-ingestion.md)).

## When HarborRAG reads this file

The API imports the file once, at its first start, and only while the install holds no
project and no connection in any tenant. Connections are stored in the control
database, with runs and settings. A failed import is recorded and never retried.

| Entry | At import |
| --- | --- |
| Entry key, such as `jira-main` | Becomes a connection in project `default` of the tenant `HARBORRAG_TENANT_ID` names (`DEFAULT` unless set). The key is the `source_key`, and the `connection_id` when it is a valid id (otherwise a slug of the key). The import also accepts a `project_id` that names another project, but `harborrag doctor` reports such an entry as invalid in this release. `jira-main` becomes `default/jira-main`, the ref `harborrag ingestions start` takes. |
| `enabled: false` | Skipped. |
| `environment:` values | Read and stored with the connection. Startup refresh can update them later. |
| `secrets:` values | Secret fields such as tokens are stored as references and resolved by the worker at run time. Non-secret fields such as account emails are stored as values and can refresh at startup. |
| An unset variable | The entry is still imported, with status `error`. A secret field is the exception: it imports as `active`, and the first run fails with `env_secret_unavailable`. Fix it with `harborrag connections update` or the API; see [Connection status](../connections.md#connection-status). |

## Supported providers

| Provider | Aliases | API `source_type` | Reads |
| --- | --- | --- | --- |
| `local` | `filesystem`, `files`, `local_files` | `local_file` | A local file or directory tree |
| `github` | `github_repo`, `github_repository` | `github` | A GitHub repository |
| `confluence` | `confluence_cloud`, `confluence_datacenter` | `confluence` | A Confluence space |
| `jira` | `jira_cloud`, `jira_datacenter` | `jira` | Jira projects and their issues |
| `sharepoint` | `microsoft_sharepoint`, `sharepoint_online` | `sharepoint` | A SharePoint site, document library, folder or files, plus modern site pages when `include_pages` is on |

## File shape

```yaml
version: 1

connectors:
  engineering-github:
    provider: github
    environment:
      repository_url: GITHUB_REPOSITORY_URL
    settings:
      branch: main
      root_path: docs
      allowed_extensions: [md, txt, pdf]
    secrets:
      token_env: GITHUB_TOKEN
```

| Field | Meaning |
| --- | --- |
| `connectors.<key>` | One connection. Several keys may use the same provider. |
| `provider` | Required; a provider or alias from the table above |
| `enabled` | `false` skips the entry at import and in `build_enabled()`; defaults to `true` |
| `settings` | Literal values of the provider's options |
| `environment` | Option name to environment variable, for values that are not secret, such as URLs and keys |
| `secrets` | `<option>_env: VARIABLE` references for credentials, such as `token_env`. Never put credentials in `settings`. |

An unknown `version` fails when the file loads. An entry with an unknown provider or
option, or a malformed mapping, is logged and skipped while the others load;
`harborrag doctor` reports it. Provider-specific values, such as a URL that is not
`https://`, are checked when the connector is built. Callbacks and custom parser objects
(`custom_parsers`, attachment callbacks, file callbacks) cannot be written in YAML; pass
them as code overrides ([Load and build](#load-and-build)).

## Local files

The `local` provider reads every file under `source_path` that passes its filters,
including logs, exports, caches and build output. Restrict discovery before the first
ingestion, or they become documents:

```yaml
connectors:
  harborrag-workspace:
    provider: local
    environment:
      source_path: LOCAL_SOURCE_PATH
    settings:
      allowed_extensions: [md, markdown, txt, pdf]
      excluded_extensions: [log]
      exclude_paths: [logs, build, dist]
      exclude_globs: ["*.log", "**/*.log", "**/logs/**", "**/*.jsonl"]
      include_hidden: false
```

| Option | Meaning |
| --- | --- |
| `source_path` | File or folder to read. A relative path written in the YAML or passed as a code override resolves against the YAML file's folder; one read from an environment variable resolves against the process's working directory. |
| `allowed_extensions` | Allowlist of file types |
| `excluded_extensions`, `exclude_paths`, `exclude_globs` | Remove candidates from the allowlist |
| `include_hidden`, `follow_symlinks` | Read hidden files; follow symbolic links |
| `max_file_size_bytes` | Larger files are skipped; for example `20971520` (20 MiB) |
| `checksum_mode` | `stat` (default) compares size and modification time; `sha256` compares content. In `stat` mode, a file whose modification time changes gets a new document version even when its bytes are the same; that version reuses the stored vectors, and `updated_at` filters see the new time. |

Filters apply to future discovery. A document that is already published leaves
through the normal source reconciliation and cleanup. The root directory a
`local_file` connection may read is set separately; see
[Connections: Local files](../connections.md#local-files).

**Skipped files.** Files left out by the extension filters, `max_file_size_bytes` or
`process_file_callback` count as skipped in the run's status, as do unreadable paths
and paths outside `source_path`. Path and glob filters, hidden files and
`excluded_dir_names` drop files without counting them. Each skipped file is logged once
as a `local.file_skipped` warning with its reason, the run ID and a `path_digest` (a
file name can name a person): the first 12 characters of the SHA-256 of its absolute
path.

```bash
printf '%s' "/data/docs/report.pdf" | sha256sum | cut -c1-12   # digest of a suspect file
```

**Discovery errors.** When the worker may not read the `source_path` folder, the run fails
at once as `authorization_failed`, with no retry: give the worker's user read and
execute permission on the folder, then start a new run. A directory below it that
discovery may not list is skipped as `unreadable`; one removed meanwhile, as `deleted`.
Any other listing error fails discovery, so the files below are not retired; Temporal
retries from the last checkpoint. A file replaced by a FIFO, socket or device fails as
`document_unsupported`, with no retry.

## Remote providers

Remote providers take URLs and source identifiers from environment variables, and
credentials from `secrets`; put the variables in `env/.env.connector` of your checkout.
The `connector credentials` check of `harborrag doctor` names every blank variable an
enabled remote entry needs. Connectors reach only public addresses by default; a
server inside your network must be listed in `HARBORRAG_CONNECTOR_ALLOWED_HOSTS`
([Network access](../connections.md#network-access)). Rate, page-size, timeout and
retry options are in [Advanced settings](../connections.md#advanced-settings).

## GitHub

See the example in [File shape](#file-shape). The owner and repository name come from
`repository_url`. A private repository needs a token (`token_env`); see GitHub's
[Managing your personal access tokens](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens).
A public repository works without one, within GitHub's limit for unauthenticated
requests ([Connections](../connections.md#add-a-connection)).

## Jira and Confluence

| Setting | Provider | Meaning |
| --- | --- | --- |
| `base_url` | both | Root URL of the site, `https://` |
| `project_keys` | Jira | Projects to read. `JIRA_PROJECT_KEY` may hold several keys separated by commas. |
| `space_key` | Confluence | Space to read |
| `content_types` | Confluence | `page`, `blogpost` or both; default `[page]` |
| `deployment_type` | both | `cloud` (sign-in `api_token`: email and API token) or `datacenter` (sign-in `pat`: personal access token, no email). When left out, a host ending in `.atlassian.net` means `cloud`. |
| `include_comments` | both | Read comments; default `true` for Jira, `false` for Confluence. Jira comments limited to a role or group are always left out. |
| `include_attachments` | both | Read attachments as documents of their own; default `false` |
| `allowed_extensions`, `excluded_extensions` | both | Filter attachments only; issues and pages are always read. An excluded type wins. See [File type filters](../connections.md#file-type-filters). |
| `max_attachment_size_bytes` | both | Default 20 MiB |

`GET /v1/admin/source-types` lists every other option with its default; see
[Add a connection](../connections.md#add-a-connection). Create tokens as Atlassian
describes for [Cloud](https://support.atlassian.com/atlassian-account/docs/manage-api-tokens-for-your-atlassian-account/)
or [Data Center](https://confluence.atlassian.com/enterprise/using-personal-access-tokens-1026032365.html).

```yaml
connectors:
  jira-main:
    provider: jira
    environment:
      base_url: JIRA_BASE_URL
      project_keys: JIRA_PROJECT_KEY
    settings:
      deployment_type: cloud
      include_attachments: true
    secrets:
      token_env: JIRA_TOKEN
      email_env: JIRA_EMAIL   # Cloud only
```

For Confluence, use `provider: confluence`, `space_key: CONFLUENCE_SPACE_KEY` in place
of `project_keys`, and `CONFLUENCE_TOKEN` and `CONFLUENCE_EMAIL`. For Data Center, set
`deployment_type: datacenter` and leave out `email_env`.

Each Jira issue's typed custom fields become filterable `fields.<key>` values; naming,
very long names and the limit of 128 fields per issue are in
[Filter evidence by Jira fields](../detailed-guides/mcp-server/search-and-explorer.md#filter-evidence-by-jira-fields).

## SharePoint

The SharePoint provider reads a site's document libraries, and optionally its modern
pages, through Microsoft Graph. It signs in as an app registered in Microsoft Entra ID
([Register an application](https://learn.microsoft.com/en-us/entra/identity-platform/quickstart-register-app)).

```yaml
connectors:
  knowledge-sharepoint:
    provider: sharepoint
    environment:
      site_url: SHAREPOINT_SITE_URL
    settings:
      drive_name: Documents
    secrets:
      tenant_id_env: MICROSOFT_TENANT_ID
      client_id_env: MICROSOFT_CLIENT_ID
      client_secret_env: MICROSOFT_CLIENT_SECRET
```

| Option | Meaning |
| --- | --- |
| `site_url` | Site to read |
| `site_id` | Graph site ID, instead of `site_url`. When both are set, they must name the same site, or the connection fails to connect. |
| `auth_mode` | `client_credentials` (app secret), `device_code` ([Delegated sign-in](#delegated-sign-in)) or `access_token`. When left out: `access_token` if a token is set, else `client_credentials`. The import from `connectors.yaml` differs: without a token or `client_secret`, an entry with `tenant_id` and `client_id` becomes a `device_code` connection. |
| `tenant_id`, `client_id` | Microsoft Entra tenant and app. Not secret, so `environment:` (`tenant_id: MICROSOFT_TENANT_ID`) works as well as `secrets:`. |
| `client_secret` | App secret for `client_credentials`; `device_code` uses none |
| `graph_api_url` | Default `https://graph.microsoft.com/v1.0`; differs only for national clouds |
| `include_pages` | Also read modern site pages ([Include SharePoint pages](#include-sharepoint-pages)) |
| `token_cache_path` | Delegated sign-in file to use instead of the default |

### Permissions

The app registration must use the `Sites.Selected` permission, granted only for the
sites it should read ([Selected permissions in OneDrive and SharePoint](https://learn.microsoft.com/en-us/graph/permissions-selected-overview)).
The connector refuses a token that carries a broader role (`Sites.Read.All`,
`Sites.ReadWrite.All`, `Sites.Manage.All`, `Sites.FullControl.All`, `Files.Read.All`
or `Files.ReadWrite.All`) and fails at startup with an authentication error. The check
applies to delegated scopes too.

### Delegated sign-in

Use `auth_mode: device_code` when the Microsoft tenant allows only delegated access.
The connector reads as a signed-in user, so it sees only what both the app grant and
that user can read. Microsoft describes the flow in
[OAuth 2.0 device authorization grant](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-device-code).

1. In the app registration, add the delegated permissions `Sites.Selected` and
   `offline_access` with admin consent, grant Read on the site, and enable **Allow
   public client flows**. No client secret is used.
2. Sign in once on the machine that runs ingestion, then enter the printed code at
   `https://microsoft.com/devicelogin`:

    ```bash
    uv run python -m harborrag_adapters.connectors.sharepoint.login \
      --tenant-id <tenant-guid> --client-id <app-guid>
    ```

    The IDs default to `MICROSOFT_TENANT_ID` and `MICROSOFT_CLIENT_ID`, read from the
    environment or else from `env/.env.connector` (or `$CONNECTOR_ENV_FILE`) in the
    current directory; nothing else is read from that file, and a connection's own
    configuration does not read these two variables. A tenant ID must be a GUID or a
    domain such as `contoso.onmicrosoft.com`. The command reaches Microsoft identity
    only through public addresses plus `HARBORRAG_CONNECTOR_ALLOWED_HOSTS` and
    `HARBORRAG_CONNECTOR_USE_PROXY`.
3. The refresh token is stored in
   `~/.harborrag/sharepoint/<harborrag-tenant>/token-<tenant>-<client>.json`, per
   HarborRAG tenant, so two tenants never share a sign-in. The tenant comes from
   `--harborrag-tenant`, else `HARBORRAG_TENANT_ID`, else `DEFAULT`. To use another
   file, set `token_cache_path` on the connection and pass the same path as
   `--token-cache-path`.
4. Step 2 serves only `harborrag ingestions start --inline`. The Temporal worker
   (`harborrag ingestions start`) cannot read your home folder, so sign it in with
   `scripts/deployment/dev.sh sharepoint-login --tenant <harborrag-tenant>` (`--device gpu`
   for the GPU worker). Without `--tenant`, the sign-in is stored for the worker's
   `HARBORRAG_TENANT_ID` (`DEFAULT`), so sign in once for each tenant that has a
   device-code connection.
   The token is kept in the `harborrag-sharepoint-tokens` Docker volume, read and
   rotated by every worker replica. If the worker image predates this command, run
   `dev.sh worker --build` first.

Each run redeems the token and stores the rotated one. An expired or revoked token fails
the run with an authentication error asking you to sign in again. `--logout` deletes
the sign-in; `dev.sh sharepoint-login --logout` or `dev.sh down --volumes` the worker's.

### Include SharePoint pages

With `include_pages: true` (default off), each modern site page is loaded as one HTML
document: the title, then its text web parts in page order. Other web parts (images,
embedded lists, news, quick links) are skipped; a page with no text loads with only
its title. Classic wiki pages are not supported. Pages use the same `Sites.Selected`
grant as files. With pages on, `.aspx` files in the drive walk are skipped, so a page
in the Site Pages library is never ingested twice. Selectors that point into a drive
(`item_ids`, `root_item_id`, or a query `path`) return files only.

### SharePoint crawl scope, allowlists, and skips

A SharePoint connection crawls exactly one scope:

| Scope | Settings |
| --- | --- |
| Whole site (every document library) | `crawl_all_drives: true` |
| One document library | default drive, or `drive_id` / `drive_name` |
| One folder | `root_path` inside that library; subfolders are included unless `recursive: false` |
| Single files | `item_ids: [<drive item id>, ...]` inside that library |

`crawl_all_drives` cannot be combined with `drive_id`, `drive_name`, `root_path` or
`item_ids`, and `item_ids` cannot be combined with `root_path`.

Optional allowlists narrow any scope. An item must pass every allowlist that is set,
checked before its content is downloaded:

| Allowlist | Example | Rule |
| --- | --- | --- |
| `allowed_tenant_ids` | `[00000000-0000-0000-0000-000000000000]` | Compared with the configured `tenant_id`. With no known `tenant_id` (a raw `access_token`), nothing is crawled. |
| `allowed_sites` | `[https://contoso.sharepoint.com/sites/Engineering]` | A site URL, a full Graph site ID, or one GUID part of it. A URL is compared with the URL Graph reports for the site, not with `site_url`. |
| `allowed_path_prefixes` | `[Policies, Runbooks/Production]` | Drive-relative folder paths; `/` allows the drive root. Folders that cannot contain an allowed path are not listed. Site pages are not filtered by path. |

`allowed_extensions` defaults to the shared list in
[File type filters](../connections.md#file-type-filters), and `max_file_size_bytes` to
20 MiB. Every extension must be readable by a HarborRAG parser, and
`max_file_size_bytes` must be greater than 0. Invalid settings (a malformed path or
URL, an unknown extension, an empty scope list) fail when the connector is built.

Declined items are logged and listed in the connector's `skipped` list with a reason:
`NOT_IN_ALLOWLIST`, `UNSUPPORTED_EXTENSION`, `EXCEEDS_SIZE_LIMIT`, `DELETED`,
`ACCESS_DENIED` or `TRANSIENT_ERROR_MAX_RETRIES`. A skipped item does not stop the run.

On HTTP 429 or 5xx the connector retries up to `max_retries` times (3 by default, at
most 10), waiting for `Retry-After` when Graph sends it, else backing off exponentially
with jitter. The run stops on invalid config, rejected credentials, or a site the app
has not been granted. When retries run out:

| Stage | Result |
| --- | --- |
| Discovery | A folder or selected item is skipped only when denied (`ACCESS_DENIED`) or deleted (`DELETED`). If listing a folder, or fetching an item `item_ids` selects, is still throttled, answers 5xx or times out, discovery fails, so the files below are not taken as removed. Temporal retries from the last checkpoint. |
| Loading a file | Skipped as `TRANSIENT_ERROR_MAX_RETRIES`; the next run picks it up. The same applies to a `Retry-After` above 300 seconds: the connector does not retry early. |

## Large runs

A Jira project of 15,000 issues with attachments discovers a few hundred thousand
documents. Discovery is checkpointed per provider page and resumes after a failure, and
each document workflow reads only its own plan page, so the run itself is bounded.
Whether it finishes depends on:

| Concern | Advice |
| --- | --- |
| Scale | Rehearse first with a connection whose `jql` selects a few hundred issues of the same project. It shows the documents-per-issue ratio, attachment sizes, failure classes (for example Word 6.0/95 `.doc` files, rejected as unsupported) and your host's throughput. Extrapolate from that. |
| Throughput | CPU-bound; reading images and scanned PDFs dominates. A 4-vCPU host with three workers does roughly half a document per second, days for 400,000 documents. A first pass with `include_attachments: false` finishes in hours; a second adds the attachments. |
| Credentials | A token that expires mid-run fails discovery after its retries. Use a service credential that does not rotate during the run. |
| Disk | Every attachment is kept as an immutable artifact (up to `max_attachment_size_bytes` each). Size the object store from the rehearsal. |
| Why it stopped | `harborrag ingestions get INGESTION_ID` shows status, counters and `error_category`. Pause, resume and cancel requests are recorded with who asked as `task.<id>.control` events in the run's event log (not on the HTTP event stream, where the status appears as `run.status`). `cancelled_at_safe_boundary` means cancelled on request, not a timeout. |

For credentialed checks against real systems, see
[Real-system smoke checks](../../developers/testing/README.md#real-system-smoke-checks).

## Load and build

```python
from harborrag_runtime.config import load_connector_catalog
catalog = load_connector_catalog("config/sources/connectors.example.yaml")
local_docs = catalog.build(
    "harborrag-workspace",
    environment={"LOCAL_SOURCE_PATH": "docs"},
    overrides={"include_paths": ["users"]},
)
```

`catalog.build(name)` refuses a disabled entry; `catalog.build_enabled()`
builds only enabled entries, keyed by name, and needs no secrets for disabled ones.
Every variable an entry references must be set and non-empty when it is built. A
connector reads its configuration when built, so build a new one after changing
settings. Precedence: `provider defaults < YAML settings < referenced environment <
code overrides.`
