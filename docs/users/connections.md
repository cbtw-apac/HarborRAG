# Connections

Connect HarborRAG to Jira, Confluence, SharePoint, GitHub or a local folder, then
run an ingestion to index its contents.

- [Test and ingest the example folder](#test-and-ingest-the-example-folder) on the
  local stack from the Quick Start.
- [Add a source over HTTP](#add-a-connection), starting with the API address,
  project and [authentication requirements](#before-you-start).
- [Add a source from the terminal](cli-reference/README.md#manage-projects-and-connections)
  using the `harborrag` CLI from a checkout.
- [Follow an ingestion](#start-and-control-ingestions) or
  [retry failed documents](#review-and-retry-failures).

## Test and ingest the example folder

The [Quick Start](../getting-started/quick-start.md) sets up the local stack and
imports `default/harborrag-workspace`. This connection indexes the repository's
`docs/` folder. From the checkout, list the connection and test it through the local API.
The API call needs a HarborRAG key in `$TOKEN` whose role is `ingestor` or higher. Create
the first one with `harborrag auth bootstrap-admin`; see
[Before you start](#before-you-start).

```bash
uv run harborrag connections list --project-id default
curl -fsS -X POST -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8000/v1/admin/projects/default/connections/harborrag-workspace/test
```

Look for `default/harborrag-workspace` in the list and `"ok": true` in the test
response. The API checks the folder inside its container, where the example source is
mounted. Use the API for this test when you run the CLI on the host.

Start the ingestion and wait for its final status.

```bash
uv run harborrag ingestions start default/harborrag-workspace --wait
```

After the run succeeds, [ask a question about the indexed documents](chat/README.md).
To read another folder, see [Local files](#local-files) for the path the worker must
be able to access.

## Terms used on this page

- **Tenant**: the isolation boundary that owns data. Everything HarborRAG stores belongs
  to one tenant, and nothing is shared between tenants. A new install has one tenant,
  `DEFAULT`. See [Tenant and workspace status](configuration/workspace-mode.md).
- **Project**: a named group of connections inside a tenant, such as `default` or
  `demo`. A project must exist before you save a connection in it.
- **Connection**: one configured data source in a project. It holds the source type
  (`source_type`), how to sign in (`credentials`), what to read (`config`), how to call
  the source (`advanced`: request rate, paging, timeouts and retries) and a display
  `name`. Its address, the `connection_ref`, is `PROJECT_ID/CONNECTION_ID`, such as
  `demo/demo-tickets`; the CLI names connections by it.
- **`source_key`**: the name that the Python SDK and the schedules declared in
  `config/sources/schedules.yaml` use for a connection; schedules created with
  `/v1/admin/schedules` name it by `project_id` and `connection_id` instead. A
  connection imported from `config/sources/connectors.yaml` keeps its YAML key, such as
  `jira-main`. A connection created through the API or `harborrag connections create`,
  or one that existed before database migration 0041, has the form
  `PROJECT_ID/CONNECTION_ID`.
- **Ingestion**, or run: one pass that reads a connection's source and indexes what
  changed.

Connections are stored in the control database, which also holds projects, settings and
ingestion history. Every ingestion worker reads the connection when a run starts, so a
change applies from the next run on every worker, with no restart.

## Where the first connections come from

The API imports `config/sources/connectors.yaml` on the first start of an empty
installation. Each YAML key becomes a connection in its declared project or
`default`, under `HARBORRAG_TENANT_ID`. For example, `jira-main` becomes
`default/jira-main`. The API records the import attempt, including failures.
See [Connector configuration](configuration/connector-config.md) for the file format.

### Refresh imported connections

The development Compose API rereads the file at startup to find environment
mappings. For the shipped mappings, edit `env/.env.connector` and run
`scripts/deployment/dev.sh up` to reload the API and worker environments.
Restarting an existing container reuses its old environment. Set
`HARBORRAG_REFRESH_CONNECTOR_ENVIRONMENT=false` to disable refresh.
Outside development Compose the default is off.

| Change | What happens at startup |
| --- | --- |
| Environment-backed settings | The API validates and saves changed values for enabled, import-managed connections in the same project. |
| Missing or invalid values, including a list containing only commas or spaces | The API skips the whole connection. Its previous filters still apply. |
| Worker token value | The worker reads the referenced variable at the start of a run. A successful authentication clears a previous authentication warning. |
| New YAML entry, project reassignment or static setting | Use the connection management API or CLI to create or update the connection. |
| Connection edited or deleted through the API or CLI | The operator’s changes take precedence. Deleted connections stay deleted. |
| Missing or changed credential endpoint | [Supply the endpoint and credential together](#repair-a-credential-endpoint). |

For custom mappings, put each non-secret variable in `env/.env.api` or explicitly
pass it through the API service’s `environment` block in
`deploy/compose/docker-compose.yml`. Keep connector tokens in `env/.env.connector`
for the worker.

### Repair a credential endpoint

If a connection was imported without a URL, or the URL changed, the API logs
`config.connector_refresh_endpoint_changed` when it detects the new destination.
Verify the destination before supplying a credential. For example, to repair
`default/jira-main`, prepare a connection body using the
[save example](#3-save-the-connection). Include the correct URL, email and
**all filters and settings you want to keep**. Omit `api_token` from the file.

```bash
harborrag connections update default/jira-main -f jira-main.yaml --secret-prompt api_token
harborrag connections test default/jira-main
```

The prompt accepts the token without echoing it. This update stores the credential
encrypted in the control database and transfers management of the connection to
the operator. Use the API or CLI for subsequent edits.

An entry with a `project_id` goes to that project instead. The import keeps the ID as
written, even one that `PUT /v1/admin/projects/{project_id}` refuses, such as `Team.A`.
You can list, read and delete such a project, but not rename it.

## Before you start

- The API's address. On the local stack it is `http://127.0.0.1:8000`; the examples
  below use `https://harborrag.example.com`.
- A HarborRAG key in `$TOKEN` whose role is `ingestor` or higher. The first key comes from
  `harborrag auth bootstrap-admin`; see
  [Issue keys with `auth bootstrap-admin`](upgrading/2.1.0.md#5-issue-keys-with-auth-bootstrap-admin)
  and
  [Configure API authentication](configuration/workspace-mode.md#configure-api-authentication).
  Every `/v1` call needs the `Authorization: Bearer $TOKEN` header, on the local stack
  too.
- A project. Creating one needs the `admin` role:

    ```bash
    curl -X PUT -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
      https://harborrag.example.com/v1/admin/projects/demo \
      -d '{"project_name": "Demo"}'
    ```

    `201` means the project was created, `200` that it existed and was updated. From a
    terminal, `harborrag projects create demo --project-name Demo` creates it and fails
    with `412` when it exists.

## Add a connection

Adding a connection takes four steps: pick the source type, test the values, save them,
and start the first ingestion. Each step needs the `ingestor` role. To fill the request
body in a browser instead, see [Swagger UI templates](#swagger-ui-templates).

### 1. Pick the source type

List the source types and the fields each one takes:

```bash
curl -H "Authorization: Bearer $TOKEN" https://harborrag.example.com/v1/admin/source-types
```

Each type returns its `auth_methods` (one JSON Schema and one set of `ui` form hints
each), a `config_schema`, an `advanced_schema`, `ui` hints for the config and advanced
fields, and its `capabilities`. A field with `writeOnly: true` and `ui.widget: secret`
is a secret. When a type has several auth methods, each method's schema has a `method`
property whose `const` is the value to send. The config and advanced schemas publish
each field's `default`: the value the connector uses when the field is left out.
`ui.widget` is `text`, `secret`, `select`, `textarea`, `path`, `list`, `toggle` or
`number`.

| `source_type` | Category | Setup | `credentials.method` |
| --- | --- | --- | --- |
| `jira` | `issue_tracker` | Jira Cloud: email and API token | `api_token` (default) |
| | | Jira Data Center: personal access token | `pat` |
| `confluence` | `wiki` | Confluence Cloud: email and API token | `api_token` (default) |
| | | Confluence Data Center: personal access token | `pat` |
| `sharepoint` | `files` | App registration with a client secret | `app` (default) |
| | | Device-code sign-in as a user | `oauth` |
| | | Microsoft Graph access token, for a one-off test | `pat` |
| `github` | `code` | Repository read with an access token | `pat` (default) |
| | | Public repository, no token | `none` |
| `local_file` | `files` | A folder the workers can read | `none` (default) |

Send `credentials.method` to pick a method, for example `"method": "pat"`. When you
leave it out, the method marked default applies.

URL fields that carry credentials (`base_url`, `api_url`, `web_url`, `graph_api_url`,
`site_url`) must be `https://`. The schemas state each type's rules with `pattern`,
`anyOf` and `allOf`, and a `PUT` or `test` that breaks them, or any other rule the
connector checks, answers `422` naming the field.

<details markdown="1">
<summary>Jira and Confluence: Cloud or Data Center</summary>

- **Cloud** (`api_token`): set `base_url` to your site, such as
  `https://your-company.atlassian.net`, `email` to the account the token belongs to, and
  `api_token` to the token. Create the token as described in Atlassian's
  [Manage API tokens for your Atlassian account](https://support.atlassian.com/atlassian-account/docs/manage-api-tokens-for-your-atlassian-account/).
- **Data Center** (`pat`): set `base_url` to your server and put the personal access
  token in `api_token`. Create the token as described in Atlassian's
  [Using Personal Access Tokens](https://confluence.atlassian.com/enterprise/using-personal-access-tokens-1026032365.html).
  A server inside your network also needs [Network access](#network-access).
- **What to read**: Jira reads the issues that `jql` or the `project_keys`,
  `issue_types`, `statuses` and `labels` filters select, and leaves out comments
  limited to a role or group. Confluence reads one
  `space_key` and the `content_types` you list (`page`, `blogpost`). Every field is in
  the type's `config_schema` and in
  [Connector configuration](configuration/connector-config.md).

</details>

<details markdown="1">
<summary>SharePoint: app registration, device-code sign-in or access token</summary>

SharePoint is read through Microsoft Graph with a Microsoft Entra app registration. In
these fields, `tenant_id` is your Microsoft Entra tenant, not a HarborRAG tenant.

- **App registration** (`app`): set `tenant_id`, `client_id` and `client_secret`.
  Register the app as described in Microsoft's
  [Register an app in Microsoft Entra ID](https://learn.microsoft.com/en-us/entra/identity-platform/quickstart-register-app)
  and add a client secret as described in
  [Add and manage app credentials](https://learn.microsoft.com/en-us/entra/identity-platform/how-to-add-credentials).
  The Graph permission the connector accepts is in
  [Connector configuration: Permissions](configuration/connector-config.md#permissions).
- **Device-code sign-in** (`oauth`): set `tenant_id` and `client_id`; no client secret
  is used. The connector reads as a user who signed in once, with Microsoft's
  [device authorization grant](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-device-code).
  The app registration's settings are in
  [Connector configuration: Delegated sign-in](configuration/connector-config.md#delegated-sign-in).
- **Access token** (`pat`): set `access_token` to a Microsoft Graph access token. It
  expires within about an hour, so it suits a one-off test rather than syncs.
- **What to read**: one site, named by `site_url`, `site_id`, or `hostname` and
  `site_path`.

The API cannot show the device-code sign-in prompt, so sign in from a terminal. On the
local stack, put the connection's IDs in `env/.env.connector` as `MICROSOFT_TENANT_ID`
and `MICROSOFT_CLIENT_ID`, then run, with the tenant the connection belongs to (the
`X-Tenant-Id` it was created with):

```bash
scripts/deployment/dev.sh sharepoint-login --tenant <harborrag-tenant-id>
```

Without `--tenant`, the sign-in is stored for the worker's `HARBORRAG_TENANT_ID`
(`DEFAULT`), and a connection in any other tenant cannot use it. It signs in inside the worker image and keeps the sign-in in the worker's
`harborrag-sharepoint-tokens` volume. Elsewhere, run the sign-in on a host whose
`token_cache_path` the workers can also read:

```bash
python -m harborrag_adapters.connectors.sharepoint.login \
  --tenant-id <entra-tenant-id> --client-id <client-id> --harborrag-tenant DEFAULT
```

Without a `token_cache_path`, the sign-in is kept per HarborRAG tenant, so pass the
connection's tenant to `--harborrag-tenant` (the default is `HARBORRAG_TENANT_ID`, else
`DEFAULT`). `token_cache_path` is a path on the worker, so only
`config/sources/connectors.yaml` and the `harborrag connections` commands can set or
change it; through the API, send it back as read, or leave it out when it was never set.

</details>

<details markdown="1">
<summary>GitHub: access token or public repository</summary>

- GitHub is read through its REST API over HTTPS, so it signs in with a token, not an
  SSH key. Create one as described in GitHub's
  [Managing your personal access tokens](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)
  and set it as `token` (`pat`).
- A public repository can be read without a token (`none`), but GitHub then allows 60
  requests an hour, which a large repository exceeds (see GitHub's
  [Rate limits for the REST API](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)).
- For GitHub Enterprise Server, set `credentials.api_url` and `credentials.web_url`.
- **What to read**: `repository_url`, or `owner` and `repo`. An SSH URL such as
  `git@github.com:acme/handbook.git` is accepted as `repository_url`; only its owner and
  name are used. Pin a revision with `ref` or `branch`, or with `commit_sha`, not both.
  The default file types leave out source code; see
  [File type filters](#file-type-filters).

</details>

A `local_file` connection reads a folder on the worker; see [Local files](#local-files).

### 2. Test the values

Send the form values to the `test` route. Nothing is saved:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  https://harborrag.example.com/v1/admin/projects/demo/connections/demo-tickets/test \
  -d '{"source_type": "jira",
       "credentials": {"base_url": "https://acme.atlassian.net",
                       "email": "bot@acme.com", "api_token": "ATATT3x..."},
       "config": {"jql": "project = DEMO"}}'
```

The answer is `200` for any valid input. When the values work, `ok` is `true`, each
entry of `checks` (`schema`, `auth`, `reachable`, `permissions`, `preview`) has
`"ok": true`, and `preview.sample` lists up to five items a sync would read. When a
check fails, `ok` is `false`, the failing check carries a `message`, and
`error_category` says why: `auth_invalid`, `auth_expired`, `forbidden` (also when the
source refuses the request itself, such as with a `400` or `422`), `unreachable`,
`rate_limited` (also for a GitHub secondary rate limit, which answers `403`), or
`secret_unavailable` when a token is an `env:` reference that only the worker can read.
A test gives up after 15 seconds. Without a body, the call tests the saved connection.

From a terminal, `harborrag connections test demo/demo-tickets -f demo-tickets.yaml`
tests a body file the same way and prints the same body. It exits 8 when `ok` is
`false`, although the route answers `200`, and 0 when every check passes. The CLI runs
the checks in its own process, so it checks a `local_file` folder on the machine where
the CLI runs: from a checkout, a connection to `/data/sources`, which exists only in the
containers, answers `"ok": false` while the same test over HTTP passes.

### 3. Save the connection

`PUT` the same body, with a display `name`:

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  https://harborrag.example.com/v1/admin/projects/demo/connections/demo-tickets \
  -d '{"source_type": "jira", "name": "Demo tickets",
       "credentials": {"base_url": "https://acme.atlassian.net",
                       "email": "bot@acme.com", "api_token": "ATATT3x..."},
       "config": {"jql": "project = DEMO"}}'
```

`201` means it was created, `200` that it was overwritten. There is no separate create
call: a `PUT` to a new `connection_id` creates it. Use the project's ID, such as
`default`, not its display name; a write that names a project by its display name
answers `404 project 'Default' not found; did you mean 'default'?`.

From a terminal, `harborrag connections create demo/demo-tickets -f demo-tickets.yaml`
creates the connection from a YAML or JSON body file and refuses an ID that already
exists with `412`. Leave the token out of the file and add `--secret-prompt api_token` to
type it without echo.

### 4. Start the first ingestion

Saving a connection never starts an ingestion. Start one:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  https://harborrag.example.com/v1/admin/ingestions \
  -d '{"project_id": "demo", "connection_id": "demo-tickets"}'
```

The answer is `202` with the new run, including its `ingestion_id` and `status`. Follow
it with `GET /v1/admin/ingestions/{ingestion_id}` until `status` is `succeeded`, or
stream its events; see [Start and control ingestions](#start-and-control-ingestions).
From a terminal, `harborrag ingestions start demo/demo-tickets` starts the run and prints
it; add `--wait` to follow it until it ends.

## Swagger UI templates

The API's interactive documentation, at `/docs`, offers a complete request body for each
setup in the table above. Open **Create or replace a connection** (or
**Test a connection**), select **Try it out**, and pick a template from the list Swagger
UI labels **Examples**:

| Template | Key |
| --- | --- |
| Jira Cloud | `jira-cloud` |
| Jira Data Center | `jira-datacenter` |
| Confluence Cloud | `confluence-cloud` |
| Confluence Data Center | `confluence-datacenter` |
| SharePoint app registration | `sharepoint-app` |
| SharePoint device-code sign-in | `sharepoint-device_code` |
| Local files | `local_file-folder` |
| GitHub public repository | `github-public` |
| GitHub private repository | `github-token` |

Each template sets `credentials.method` and lists every `config` and `advanced` field
with the value a sync uses when you leave it as is: the connector's own defaults, such
as `max_comments: 1000` for Jira or the default file types for SharePoint. Replace the
placeholder values, such as `bot@acme.com` and `ATATT3x…`, then run it. `project_id` is
filled with `default`; type a new `connection_id` to create a connection.

To edit a saved connection, read it with **Get a connection** and copy its
`credentials`, `config` and `advanced` into the `PUT` body with `source_type` and
`name`. The other fields of the response, such as `status` and `created_at`, are
rejected in a request. A secret reads back as its status; leave it out, or paste the
status back, to keep the stored value.

## Read, change and delete connections

These routes need the `ingestor` role, except the picker, which a `reader` may call for a
project its grants reach: the whole tenant, the project or one of its sources.
Like every management route, the others need a tenant-wide grant of that role; a
project-scoped ingestor or admin gets `403 forbidden` for now.

| Call | What it does |
| --- | --- |
| `GET /v1/admin/connections` | Every connection in the tenant, those needing attention (`needs_reauth`, `error`) first. Filter with `project_id`, `source_type`, `status` (`active`, `needs_reauth`, `error` or `deleting`) and `scheduled` (`true` keeps the connections that have a schedule that is not paused, `false` the others, before the page is cut); page with `limit` and `cursor`. |
| `GET /v1/admin/projects/{project_id}/connections/{connection_id}` | One connection. Secrets come back as their status, never the value. The `ETag` header is the version. |
| `PUT /v1/admin/projects/{project_id}/connections/{connection_id}` | Creates or overwrites the connection. `config` is replaced whole, and so is `advanced` unless it is left out. Send `If-Match` with the `ETag` you read to fail with `412` if someone changed it since, `If-Match: *` to update only, or `If-None-Match: *` to create only. `source_type` cannot change (`409 immutable_field`, `details` `{"field": "source_type"}`). A `PUT` that changes nothing stores nothing: the `ETag` and `updated_at` stay the same. Saving never starts an ingestion. |
| `DELETE /v1/admin/projects/{project_id}/connections/{connection_id}` | Answers `202` with a `job_id`. In the background, the connection's schedules of `/v1/admin/schedules` are removed first, so no slot starts a run during the removal; then its documents leave Qdrant and the graph, then its stored secrets and the settings saved for its ingestions are deleted. Without `purge=true` the connection is then hidden, with its Postgres history kept: no read or list shows it, and a `PUT` of the same `connection_id` creates it again as the same source. `purge=true` also drops its Postgres history and then the connection itself, but not its files in the object store. A `DELETE` of a connection that is already being deleted returns the running removal's `job_id`, or `409 invalid_state` when the two ask for a different `purge`. While a cleanup of the connection's documents keeps failing, the connection stays `deleting`; see [A connection removal stays `deleting`](troubleshooting/README.md#a-connection-removal-stays-deleting). |
| `GET /v1/projects/{project_id}/connections` | The connection picker for the search filter: the project's connections whose source the key's grants cover, each with its document count. A project outside the grants answers `404 not_found`, the same as one that does not exist. |

A connection deleted without `purge=true` keeps its source row with the status
`deleted`, because its documents in Postgres still name that source. The row is hidden
from every read and list. A `PUT` of the same `connection_id` in the same project
revives the same source, so its documents keep their project and source; it answers
`201`, `If-None-Match: *` succeeds, and `If-Match` fails with `412` because the connection
does not exist. The revival keeps the `source_type`: a `PUT` with another one answers
`409 immutable_field`. To drop the Postgres history of a connection deleted without
`purge=true`, revive it this way and then delete it with `purge=true`, or delete its
project. The same `connection_id` in another project creates a new, separate
source. The row also keeps its `source_key`. A `connectors.yaml` entry that pins the
same `source_key` under another project or `connection_id` is therefore skipped, and
the import logs `config.connection_import_connection_exists`. Give such an entry a
key no deleted connection holds. A connection created through the API cannot meet this,
because its `source_key` defaults to `PROJECT_ID/CONNECTION_ID`.

A retry of an ingestion from before the delete can fail, because the settings saved for it
are gone. Start a new ingestion of the revived connection instead: it indexes every document
again, the failed ones included.

Once a removal has run, with or without `purge=true`, stored chat answers that cite the
connection's documents come back redacted, and no later turn sends them to the model. The
answers themselves stay stored; see
[Redacted answers](chat/memory.md#redacted-answers).

A purge leaves the files that the connection's ingestions stored in the object store: the
documents as they were fetched, and the text and chunks made from them. The retention
sweep finds such files through the Postgres history, so after a purge it no longer
removes them.

If [summarization](configuration/graph-build-config.md#summarization) is on, a purge also
deletes the connection's summary cards from the table `summary_cache`, except a card that
another connection's content also produced. Two kinds of card stay in that table, because
nothing there says which connection they came from: cards of earlier document versions, and
partial cards of content that needed more than one model call.

`DELETE /v1/admin/projects/{project_id}` removes a project that has no live
connections. When its only connections are deleted ones, it purges them inside the
request, with or without `cascade=true`, then deletes the project. If that purge fails,
the answer is `503`, the project stays, and sending the same request again tries the
purge again. A purge waits while a cleanup of the connection's documents keeps failing,
so each retry answers `503` until that cleanup succeeds. If the API stops before the
request ends, an API process finishes the delete, unless the project has a live connection
or an access grant by then: the project then stays. A project that still has a live
connection, one still `deleting` included, answers `409 in_use` unless you send
`cascade=true`. Then a background job purges the deleted connections first, then the live
ones, and an API process retries it every 60 seconds until the project is gone. To find a
cleanup that keeps failing, see
[A connection removal stays `deleting`](troubleshooting/README.md#a-connection-removal-stays-deleting).

A delete answers `409 already_running` while an ingestion of the connection runs, or of a
connection in the project. `details.ingestion_id` names the run, so you can cancel it or
wait for it. For a project, `details.connection_ref` names the connection too.

While a project is being deleted, a `PUT` of it or of a connection in it answers
`409 invalid_state`, because the delete would take what you save. Sending the `DELETE` with
`cascade=true` again returns the `job_id` of the removal that is already running. Once the
project is gone, you can use its `project_id` for a new one.

A purge or a project delete answers `409 in_use` while an access grant names what it would
delete. Revoke the grants in `details.grant_ids` first. A source or project that is being
removed takes no new grant. If a purge still finds a grant once it has started, it removes
nothing, and the API logs `control_plane.connection_removal_failed`, or
`control_plane.project_removal_failed` for a project, with the `job_id` the delete returned
and `error_code=in_use`. It tries again every minute, so revoking the grant is enough to
let it finish.

A connection read, saved or listed through `/v1/admin` carries `next_run_at`: the
earliest next slot among its schedules that are not paused; see
[Scheduled ingestion](scheduled-ingestion.md). It is `null` when the connection has no
such schedule, has only paused ones, or while `schedules.enabled` is `false`. From a
terminal, `harborrag connections list` takes the same filters, with `--status deleting`
and `--scheduled` or `--no-scheduled`.

The same reads also carry `source_id`, the ID that access grants name. A grant on one
source names it; see [Administer Access](access-administration.md#4-grant-the-group-a-role).

## Start and control ingestions

These routes need the `ingestor` role. A run reads the connection as it was when the run
started; a change applies from the next run. A connection imported from `connectors.yaml`
sits in project `default`, unless its entry sets `project_id`, with its YAML key as
`connection_id`.

### `POST /v1/admin/ingestions`

Starts an ingestion of the connection that `project_id` and `connection_id` in the body
name, and answers `202` with the run and its `Location`.

| Body field | Meaning |
| --- | --- |
| `project_id`, `connection_id` | The connection to ingest. Required. |
| `mode` | `incremental` (default) or `force`; see [Ingestion modes](ingestion-modes.md). |
| `updated_after` | Re-read items changed since this date-time, for example to backfill a window. It needs a UTC offset, such as `2026-11-01T00:00:00Z`. |
| `item_refs` | Not supported yet: a non-empty list answers `501 not_supported`. |

A second start while one runs answers `409 already_running`, with `details.ingestion_id`
naming the running ingestion, or `null` when another start of the same connection is
still registering its run. An unknown project or connection is `422 reference_not_found`.
A connection whose stored values fail its source type's schema is
`422 validation_error` with each failing field, and nothing starts.

### `GET /v1/admin/ingestions`

Runs in the tenant, newest first. Page with `limit` (default 20, 1 to 100) and
`cursor`, which works only with the filters it came from; any other cursor is
`422 validation_error` on `cursor`. A run in another tenant is `404`. The filters:

| Filter | Keeps |
| --- | --- |
| `project_id` | The runs of the project's connections. |
| `connection_ref` | The runs of one connection, as `project_id/connection_id`. |
| `status` | `queued`, `running`, `paused`, `succeeded`, `failed` or `cancelled`. |
| `trigger` | The runs a `user`, an `api_key` or a `schedule` started, as `triggered_by.principal_type` shows. A run started over HTTP with a personal key records `user`, and with a service key `api_key`. A run that records no starter, such as one from `config/sources/schedules.yaml`, counts as `user`. |
| `schedule_id` | The runs that schedule of `/v1/admin/schedules` started, its triggered runs included. With `trigger=user` or `trigger=api_key`, the page is empty. |
| `created_after` | Runs created at or after a date-time with a UTC offset, such as `2026-11-01T00:00:00Z`; without the offset it is `422`. |

`project_id` and `connection_ref` also keep the runs of a connection deleted without
`purge=true`. A deleted connection that was imported from `connectors.yaml` with a key
that has no `project_id/` prefix, such as `jira-main`, is the exception: its runs no
longer match either filter until a `PUT` of the same `connection_id` creates it again,
which keeps its key.

From a terminal, `harborrag ingestions list` takes the same filters, such as
`--trigger schedule` and `--schedule-id demo-tickets-hourly`.

### `GET /v1/admin/ingestions/{ingestion_id}`

One run: `ingestion_id`, `tenant_id`, `project_id`, `connection_id`, `mode`, `status`,
`counters` (`discovered`, `processed`, `skipped`, `failed`), `stages` (see below),
`error_category`, `error_message`, `triggered_by`, `settings_revision`,
`connection_revision`, `workflow_id`, `run_id`, `trace_id`, `links` (`temporal`,
`grafana`, `langfuse`), `created_at`, `finished_at`.

`error_message` explains a run that stopped on a blocked address (`destination_blocked`): it
names the host and `HARBORRAG_CONNECTOR_ALLOWED_HOSTS`. It is `null` for every other failure.

When a run is still active, this read checks its workflow. If it was terminated in
Temporal, the run is recorded as `cancelled` with `finished_at` set. If it is paused in
Temporal, the run reads as `paused` until it is unpaused there or resumed here. That pause
stops only the run's own workflow: a batch it already started carries on, so `counters`
can still change. If Temporal cannot be reached, the stored status is returned and the
next read can retry. Listing runs does not perform this check: a run paused in Temporal is
listed, and filtered by `status`, under its stored status, such as `running`.

`counters.processed` counts the documents the run published. `counters.skipped` counts
three kinds:

- documents that were unchanged;
- documents skipped during the run, such as one that no longer yields any text (see
  [`GET /v1/admin/ingestions/{ingestion_id}/documents`](#get-v1adminingestionsingestion_iddocuments));
- items skipped at discovery, such as files outside a local connection's
  `allowed_extensions`, which also count in `counters.discovered`.

`stages` has one `{"stage", "done", "failed", "total"}` entry for each pipeline stage,
in order: `capture`, `interpret`, `commit`, `derive`, `publish`. These are the same
stage names that the documents page and the failure inbox use.

- `total` is `counters.discovered` minus `counters.skipped`: the documents that go
  through the pipeline.
- `failed` counts the documents that failed in that stage.
- `done` counts the documents that got past the stage: every published document, plus
  each failed document that failed in a later step. Chunking belongs to `interpret` but
  runs after both `commit` steps, so a document that fails while chunking still counts
  as done in `commit`.

The counts come from documents that have finished. A document still in the pipeline
does not count anywhere yet, so while a run is going the counts trail what is actually
happening. They are exact once the run ends.

### `POST /v1/admin/ingestions/{ingestion_id}/pause`, `/resume`, `/cancel`

These answer `200` with the run after waiting for the new status: up to about 25 s for
pause (15 s for the run to take the pause, then 10 s for the paused status), 10 s for
resume and 30 s for cancel. If the wait ends first, the answer is the run as it stands.

- `pause` is allowed from `queued` or `running`, and `cancel` from `queued`, `running`
  or `paused`. `resume` is allowed from `paused`, and from `queued` or `running` while the
  workflow holds a pause it has not applied yet, such as one sent during discovery;
  resuming takes that pause back. Any other state, including `queued` or `running` with no
  pending pause, is `409 invalid_state`, and the run is unchanged.
- A run paused in the Temporal UI counts as `paused`: `resume` unpauses it, and `pause` is
  `409 invalid_state`.
- `cancel` starts no further document and cancels the documents in flight. Each of them
  is recorded as a failure with the category `document_release_cancelled`, so
  `retry-failures` can run it again. A document caught while it publishes finishes publishing instead, and counts
  as published. The run usually reaches `cancelled` within a few seconds, inside the
  wait. Once the answer shows `cancelled`, a new ingestion of the connection can start.
- A cancel sent during discovery stops discovery at its next heartbeat, within about a
  minute, so the answer may still show `running`. The run then ends `cancelled` with no
  document processed, and `counters.discovered` keeps the count discovery had recorded.
  Until the run shows `cancelled`, a new start of the connection answers
  `409 already_running`.
- A retry run, started by `retry-failures` or `POST /v1/admin/failures/retry`, can be
  cancelled but not paused or resumed: `pause` and `resume` on it are
  `409 invalid_state`. One paused in the Temporal UI can only be unpaused
  there, and a cancel takes effect once it is.
- Cancelling a run whose Temporal workflow was already terminated records it as
  `cancelled`. So does cancelling a running or paused run, or a retry run, whose
  workflow Temporal no longer has, for example after its history passed the namespace
  retention; its `error_category` is then `workflow_not_found`.
- Cancelling a queued run whose workflow Temporal does not have, because it never
  started or was lost, records it as `cancelled` at once, with `error_category`
  `workflow_not_found`. If a start of that workflow races the cancel, the run's first
  activity refuses the cancelled run, so it stays `cancelled`.
- With `workflow.native_pause` on, as in the shipped `config/temporal.yaml`, a run paused
  by HarborRAG shows as Paused in the Temporal UI. With it off, the run shows as Running,
  and the Current Details of its `harborrag-source:<ingestion_id>` workflow read
  `Paused by HarborRAG at <time>; resume with POST /v1/admin/ingestions/<ingestion_id>/resume`.
  While a cancel is pending they read `Cancelling at HarborRAG's request since <time>`,
  with `<time>` in UTC, such as `2026-12-01T09:00:00Z`. They are empty while the run
  runs; its batch and document workflows have none. Pause and resume a run here or with
  `harborrag ingestions`, not in the Temporal UI, whose native pause can hang the run on
  Temporal 1.31.

With native pause enabled, you can also choose **Unpause** on the paused
`harborrag-source:<ingestion_id>` workflow in Temporal. The source resumes its active
batch and completes once ingestion finishes. For a pause applied by a worker from
before this fix, use `harborrag ingestions resume INGESTION_ID` or the resume endpoint.

### `POST /v1/admin/ingestions/{ingestion_id}/retry-failures`

Starts a new run for the documents that failed in a `succeeded`, `failed` or `cancelled`
run and can be retried. It answers `409 invalid_state` when the run is still active or no
failure can be retried, even with `counters.failed` above 0. Answers `202` with
the new run and its `Location`.

It also answers `409 invalid_state`, and starts nothing, when the run was processed with a
different processing configuration from the one in use now. That happens after an upgrade
that changes how documents are processed, or after a change to the deployment's parser,
chunking or embedding configuration. A retry reuses the work the run stored, so it cannot
switch to the new configuration. The message names the parts that differ, such as
`chunk_strategy`. Start a new ingestion of the connection instead: it
[reprocesses the documents](configuration/runtime-settings.md#what-reprocesses-on-the-next-sync)
with the current configuration. Changing a runtime setting such as `chunking.max_tokens`
does not block a retry, because the run keeps the settings it started with.

The API compares the run with its own configuration, not with a worker's. After editing
`parsers.yaml` or `chunking.yaml`, restart both the API and the workers. While they differ,
the API can refuse a retry that a worker not yet restarted would still accept.

### `GET /v1/admin/ingestions/{ingestion_id}/events`

Server-Sent Events of one run: a replay of what is stored, then a live tail that ends
after `run.completed`.

- The response opens at once with `200`, and a `: ping` comment arrives every 15 s while
  nothing else does, even before the first event.
- A stream still open after `api_stream_timeout_seconds` (600 s by default) ends with an
  `error` event whose `code` is `deadline_exceeded`.
- While the stream is open, the API runs the request's key check again at least every
  `HARBORRAG_ACCESS_CACHE_TTL_SECONDS` (60 by default), counted from when it last read the
  key's permissions. When the key is revoked or
  expires, its grants no longer allow ingestions in the tenant, or permissions cannot be
  read, one `error` event `{"code", "message"}` ends the stream, with the code the same
  call would get now, such as `unauthenticated`.
- When the run's events can no longer be read, for example because Postgres went down, one
  `error` event ends the stream too, such as `dependency_unavailable`. Reconnect with
  `Last-Event-ID` to continue after the last event you got.
- A run that ended gets its `run.completed` when a watcher reads it, once, even if no
  event was sent live. Reconnecting to an ended run with nothing stored after
  `Last-Event-ID` answers `204`, so a browser `EventSource` stops reconnecting.
- Each frame has an integer `id` that only increases, and a reconnect with
  `Last-Event-ID` resumes after that ID.
- `run.status` is `{"status", "counters"}` (the run's status and counters), sent when
  either changes, so a pause or resume shows as the new status. It covers `queued`,
  `running` and `paused`; the terminal state arrives only in `run.completed`.
- `stage.progress` is `{"stage", "done", "total"}` and counts the documents that left
  the pipeline (`processed` + `skipped` + `failed`) against `counters.discovered`, under
  stage `publish`.
- `document.failed` is `{"document_id", "stage", "error_category"}` for each failed
  document, with the document's source reference when it has one and the `stage` and
  `error_category` of the documents page.
- `run.completed` is `{"counters", "finish_reason"}`, where `finish_reason` is the final
  status (`succeeded`, `failed` or `cancelled`), so a cancel arrives here.

A run in another tenant is `404`.

### `GET /v1/admin/ingestions/{ingestion_id}/documents`

One item per document: `document_ref`, `title`, `document_id`, `status` (`succeeded`,
`skipped` or `failed`), `stage` (`capture`, `interpret`, `commit`, `derive` or
`publish`), `error_category` and `duration_ms` (`null` for now). `document_ref` is the
connector's own identifier for the document and stays stable even when the title
changes; `title` is the document's readable name (its filename, page title or issue
summary) and is `null` when the connector has none. Filter with `status=all` (default),
`succeeded`, `skipped` or `failed`; page with `limit` (default 20, 1 to 100) and
`cursor`.

`skipped` covers an unchanged document and one the run skipped, with `stage` `publish`
and `error_category` `null`. A document that stops yielding any text, such as a file
emptied at the source or an attachment replaced by an image-only scan, is `skipped`
too: its previous version is retired, so its old text leaves search. The run stores
the reason `no_indexable_content` with the document's result, but this route does not
return it yet. Such an item, and one whose last attempt the parser rejected, has no
active version, so every later run fetches and parses it again instead of counting it
as unchanged.

## Review and retry failures

These routes need the `ingestor` role.

### `GET /v1/admin/failures`

The failure inbox: each document's latest failed result in the tenant. Each item has a
`title`, the document's readable name, alongside its `document_ref`; `q` matches both.
Filter with `project_id`, `connection_ref`, `error_category` (`unknown` matches failures
without a code), `stage` (`capture` also matches stages with no mapping), `q` and
`resolved` (default `false`; a document is resolved once a later result for it
succeeded, was unchanged, skipped or removed). The response carries `counts` per
`error_category` over the whole filter; `total` is present only with
`include_total=true`. Page with `limit` and `cursor`.

### `POST /v1/admin/failures/retry`

Retries unresolved failures. The body has exactly one of `ids` (failure IDs) or `filter`
(`connection_ref`, `error_category`, `stage`), else `422 validation_error`. It starts
one retry run per original run and answers `202` with
`{"ingestion_id", "ingestion_ids", "queued"}`: the first new run, every new run, and the
number of documents queued. Runs that cannot be retried, including those processed with
[a different processing configuration](#post-v1adminingestionsingestion_idretry-failures),
are skipped, and only started runs are reported. When every matching run is refused, the
answer is the first refusal. When no unresolved, retryable failure matches, no run starts
and the answer is `409 invalid_state`, so a `202` always means at least one run started.

## Secrets

A secret field accepts a value or a reference:

| You send | What is stored |
| --- | --- |
| `"api_token": "ATATT3x..."` | The value, encrypted in the control database. Sending the value already stored keeps it, and clears a `needs_reauth` status. |
| `"api_token": {"secret_ref": "env:JIRA_TOKEN"}` | A reference: the worker reads `JIRA_TOKEN` from its own environment when the run starts. Only `config/sources/connectors.yaml` and the `harborrag connections` commands can set one; the API answers `422` and asks for the value. |
| The field left out, or its status sent back | The stored value or reference is kept. Re-saving a form without the key keeps it. |
| `"api_token": null` | Refused with `422` and `required`; the stored value is kept. Every secret is required by its auth method, so switch `method` to drop it. |

If a sync fails with `env_secret_unavailable`, check the worker log for
`connections.env_secret_unavailable`. The reason is `unset` when the variable is
absent and `empty` when it is blank or contains only whitespace. The worker logs
only approved connector variable names. For a custom name, `env_var=hidden`
means you need to check the reference in the connection configuration.
Set the variable in the worker environment, recreate the worker and start a new sync.

A missing stored secret or an unconfigured resolver stops ingestion with
`secret_unavailable`. Neither failure triggers an automatic retry. An API connection
test can also report `secret_unavailable` when only the worker has the variable.
The API cannot determine whether the worker has it.

A stored secret is kept only for the same auth method and the same endpoint. Switching
`method` drops the old method's secrets, and they are deleted like a replaced secret.
Changing `base_url`, `api_url`, `web_url` or `graph_api_url` without sending the secret
again answers `422` with `send it again: base_url changed`, so a stored secret is never
sent to a new host.

Reads return a status instead of the value:

```json
"api_token": {"set": true, "last4": "9f2c", "updated_at": "2026-10-28T09:14:03Z", "from": "stored"}
```

`last4` is `null` for references and for values shorter than eight characters. A
replaced stored secret is deleted once no running ingestion still uses it. Secrets never
appear in responses, logs, error details, exports or workflow history: workflows carry
references, and the worker resolves them.

Stored values are encrypted with `HARBORRAG_SECRETS_ENCRYPTION_KEY`, which the API and
every worker must share. Back the key up: without it, stored secrets cannot be read and
must be entered again.

- On the local stack, `scripts/deployment/dev.sh` writes a new key to
  `env/.env.database` when the key is blank and no database volume exists yet. When the
  key is blank but the volume already holds a database, `dev.sh` stops with
  `HARBORRAG_SECRETS_ENCRYPTION_KEY is blank in <file>, but <volume> already holds a database; restore the key it was written with.`
- To set a key by hand, generate one with `openssl rand -hex 32`.
- In production, mount the key as a file, such as a Docker or Kubernetes secret, and set
  `HARBORRAG_SECRETS_ENCRYPTION_KEY_FILE` to its path.

## Network access

Connectors, and connection tests run by the API, reach public addresses only. A
connection whose host resolves to a private, loopback, link-local or reserved address,
such as `10.0.0.5`, `172.18.0.1`, `127.0.0.1` or the cloud metadata address
`169.254.169.254`, fails its `reachable` check with a message naming the address. The
check runs on the address each connection actually reaches, so a DNS answer that changes
later is caught too.

To reach a host inside your network, such as Jira Data Center, list its host name or
network in `HARBORRAG_CONNECTOR_ALLOWED_HOSTS`, in both `env/.env.connector` (workers)
and `env/.env.api` (tests):

```dotenv
HARBORRAG_CONNECTOR_ALLOWED_HOSTS=jira.acme.internal,10.20.0.0/16
```

Each process reads these variables once, when it starts, so recreate the containers after a
change.

Connectors ignore `HTTP_PROXY` and `HTTPS_PROXY` and connect directly, so a proxy
variable never switches these checks off. To send connector traffic through a proxy,
also set `HARBORRAG_CONNECTOR_USE_PROXY=true` in both env files. HarborRAG then checks
the target host's own addresses before handing the request to the proxy, which decides
where it finally goes.

## Advanced settings

`advanced` controls how HarborRAG calls the source. Its fields come from the type's
`advanced_schema`:

| Field | Types | Connector default |
| --- | --- | --- |
| `requests_per_minute` | Jira, Confluence, SharePoint, GitHub | 60 (Jira, Confluence), 120 (SharePoint, GitHub) |
| `page_size` | Jira, Confluence, SharePoint | 50 (Jira), 25 (Confluence), 100 (SharePoint) |
| `request_timeout_seconds` | Jira, Confluence, SharePoint, GitHub | 30, 60 for SharePoint |
| `max_retries` | Jira, Confluence, SharePoint, GitHub | 3; at most 10 |
| `backoff_factor` | Jira, Confluence, SharePoint, GitHub | 0.5 |

Local files have no advanced settings. `advanced` stays on the connection; the settings
store holds only the keys of [Runtime settings](configuration/runtime-settings.md).

| You send | Result |
| --- | --- |
| `advanced` left out | The stored values are kept. |
| `"advanced": {"page_size": 20}` | Replaces the stored values; other fields use the connector default. |
| `"advanced": {}` | Every field uses the connector default. |
| `"advanced": {"page_size": null}` | That field uses the connector default. |

Jira, Confluence and SharePoint accept a `page_size` from 1 to 100, and every type a
`max_retries` from 0 to 10. A larger `max_retries` is refused: a `PUT` answers
`422 validation_error`, a `connectors.yaml` entry is imported with status `error`, and
starting a run of a stored connection that still holds one answers
`422 validation_error` until you lower it. Settings imported from `connectors.yaml`,
such as `requests_per_minute: 600`, show up here.

## File type filters

`config.allowed_extensions` keeps only the listed file types, and
`config.excluded_extensions` drops the listed ones. Write them with or without the dot
and in any case: `pdf`, `.PDF`. An excluded type wins over an allowed one.

When `allowed_extensions` is left out, every source type keeps the same document and
image types: `md`, `markdown`, `txt`, `pdf`, `docx`, `doc`, `epub`, `odt`, `pptx`,
`csv`, `xlsx`, `png`, `jpg`, `jpeg` and `html`. An explicit empty list,
`"allowed_extensions": []`, keeps every type, except for SharePoint, which needs at
least one.

| `source_type` | What the filters apply to |
| --- | --- |
| `jira`, `confluence` | Attachments only; issues and pages are always read |
| `sharepoint` | Files in the document libraries |
| `local_file`, `github` | Files |

The default list leaves out source code, so a GitHub connection that should read `.py`
or `.yaml` files lists them, or sends `[]`.

For Jira and Confluence, the type comes from the attachment's file name, or from its
media type when the name has none, so `allowed_extensions: [pdf]` keeps a PDF called
`report`. An attachment the filter drops is not downloaded.

```json
"config": {"project_keys": ["DEMO"], "include_attachments": true,
           "allowed_extensions": ["pdf", "docx"], "excluded_extensions": ["exe"]}
```

Changing a filter keeps the connection's source scope. Documents for files the filter now
drops are removed after two completed runs in a row, `incremental` or `force`. A run
narrowed with `updated_after` never removes documents.

## Document limits

Each connection skips a file or attachment larger than its size limit, before
downloading it. When the connection does not set one, the limit is 20 MiB (20,971,520
bytes):

| `source_type` | Field |
| --- | --- |
| `jira`, `confluence` | `config.max_attachment_size_bytes` |
| `sharepoint`, `local_file`, `github` | `config.max_file_size_bytes` |

A connection can set a different size, and connections imported with a larger size keep
it. GitHub never reads a file above its 100 MB blob limit.

The parsers then refuse a document that is too large to read, whatever the connection
says. The document is reported as failed and is not retried:

| Document | Limit |
| --- | --- |
| PDF | 200 pages |
| Image | 25 megapixels |
| Spreadsheet, CSV included | 50,000 rows or 200,000 cells per file |
| Office and EPUB files that are ZIP archives, such as `docx`, `xlsx` and `odt` | 256 MiB unzipped, 5,000 members, 100:1 compression per member |
| Any Office file, `rtf` included | 2 GB of memory and two minutes to read, and about 16 million characters of text |

The PDF and image limits are set in `config/ingestion/parsers.yaml`
([Parser configuration](configuration/parser-config.md)).

## Tenants

A key belongs to one tenant, and a call that names none acts in it. A call names a tenant
with `X-Tenant-Id` or `?tenant_id=`. Naming another tenant gives `404 not_found`, the
same answer as a missing one, unless the key's grants span every tenant; such a key that
names none gets `400 tenant_required`. The CLI takes the tenant from `--tenant`. See
[Tenant and workspace status](configuration/workspace-mode.md).

## Local files

A `local_file` connection reads a path on the worker. When `HARBORRAG_LOCAL_SOURCE_ROOT`
is set, `source_path` must be an absolute path inside that directory, and a symbolic
link out of it is refused too.

- Only `HARBORRAG_LOCAL_SOURCE_ROOT` sets the root. `LOCAL_SOURCE_PATH` does not.
- Set the same value on the API and the workers. The compose files do.
- Leave it unset for the `harborrag` CLI on the host of the Compose stack. The CLI checks
  `source_path` against its own value, so with a container path such as `/data/sources` it
  refuses folders on this machine, and with a folder on this machine it refuses the
  stack's connections. The CLI reads the variable from its environment or, in a checkout,
  from `env/.env.database`.
- A connection the stack ingests names the folder as the containers see it, such as
  `/data/sources`. The CLI also saves a folder that only this machine has, and the worker
  then refuses to ingest it; see [Troubleshooting](troubleshooting/README.md).
- `harborrag connections test` and `harborrag ingestions start --inline` look for the
  folder on the machine where the CLI runs, not in the containers.
- Without a root, the API refuses `local_file` connections with `422` on
  `config.source_path`, since any file the workers can read would otherwise be accepted.
  `config/sources/connectors.yaml` and the `harborrag connections` commands can still add
  them.
- With the default `config.checksum_mode`, `stat`, a file whose modification time
  changes gets a new document version even when its bytes are the same; the version
  reuses the stored vectors. Reading a file, which moves only its access time, is not a
  change. See
  [Connector configuration: Local files](configuration/connector-config.md#local-files).

## Connection status

| Status | Meaning |
| --- | --- |
| `active` | The connection works. |
| `needs_reauth` | A run's credentials were rejected. Fix them with `PUT`; the next run that authenticates sets it back to `active`. |
| `error` | The stored values do not match the source type, for example an entry imported with a missing environment variable. The API does not return the failing fields yet; send a complete `PUT` to fix it, which sets the status back to `active`. |
| `deleting` | A delete is running. |

## Errors

Errors use `{"error": {"code", "message", "details", "trace_id"}}`. A
`422 validation_error` lists each failing field in `details` as
`[{"field": "credentials.base_url", "issue": "..."}]`; fields are named
`credentials.<name>`, `config.<name>` or `advanced.<name>`. The CLI prints the same
envelope on stderr with `-o json`, and exits with the code its
[status maps to](cli-reference/README.md#read-errors-and-exit-codes).

An ID in an admin path, filter or body is `422 validation_error` when it is empty, holds a
control character or is longer than 128 characters (192 for a `connection_ref`). To list
everything, leave a filter out instead of sending it empty. A name or description may hold
any character except NUL.

## Removed routes

These are gone in 2.0.0 and answer `404`, with no deprecated alias:

| Route | Replacement |
| --- | --- |
| `GET /v1/connections` | `GET /v1/admin/connections` |
| `/api/v1/sources*` | `/v1/admin/projects/{project_id}/connections/{connection_id}` |
| `POST /v1/ingestions` | `POST /v1/admin/ingestions` |
| `/v1/ingestions/{task_id}*` | `/v1/admin/ingestions/{ingestion_id}*` (`/stream` is `/events`; its `task.<id>.progress`, `.done` and `.control` events are now `run.status`, `stage.progress`, `document.failed` and `run.completed`) |
| `/v1/schedules*` | `/v1/admin/schedules*`, which does not list the schedules created through the old routes; see [Schedules created in 1.x](scheduled-ingestion.md#schedules-created-in-1x) |
