# Administer Access

Give a person access to a tenant's documents: add the user, put them in a group, grant the group a role, issue a key, and check the result. Every step is a call to `/v1/admin`.

You need:

- A running HarborRAG API and the `harborrag` command, pointed at the same control database as the API.
- A tenant, here `DEMO`. Replace it with yours.
- A key that holds an admin grant on the whole tenant, in `$TOKEN`. The first one comes from the command in step 1.

The examples use `https://harborrag.example.com` for the API. Replace it with your own address. Every call acts in the tenant of the key; a call that names another tenant in `X-Tenant-Id` or `?tenant_id` answers `422 validation_error`, even for an admin of every tenant. Every call sends the header `Authorization: Bearer $TOKEN` and, with a body, `Content-Type: application/json`. A call answers `429 rate_limited` when it goes over the API's rate limit. Retry after the seconds in `Retry-After`.

## 1. Create the tenant's first admin

Run this once per tenant, where the CLI can reach the control database:

```bash
harborrag auth bootstrap-admin --tenant DEMO --email alex.example@example.com --name "Alex Example" --expires-in 7d
```

It prints the new user, group, grant and key IDs and writes the key's secret to a file (`--secret-output` names a new file; the default is `~/.harborrag/keys/admin.key`). Read the secret from that file into `TOKEN`. The secret is never printed.

## 2. Add the user

```bash
curl -X POST https://harborrag.example.com/v1/admin/users \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"email": "sam.example@example.com", "display_name": "Sam Example"}'
```

The answer is `201` with `{"user_id": "usr_..."}`. The email is stored in lower case, and a second user with the same email in any case is `409 already_exists`, with `details.existing_id` naming the first.

## 3. Create a group and add the user to it

```bash
curl -X POST https://harborrag.example.com/v1/admin/groups \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "Readers"}'

curl -X POST https://harborrag.example.com/v1/admin/groups/<group_id>/members \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"user_id": "<user_id>"}'
```

Both answer `201`. Use the `group_id` and `user_id` that the earlier calls returned. A user already in the group is `409 already_exists`.

## 4. Grant the group a role

```bash
curl -X POST https://harborrag.example.com/v1/admin/grants \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"group_id": "<group_id>", "role": "reader"}'
```

The role is `reader`, `ingestor` or `admin`. With no `project_id` and no `source_id` the grant covers the whole tenant. Add `"project_id": "<project_id>"` to cover one project, or `"project_id"` with `"source_id": "<source_id>"` to cover one source. The answer is `201` with `{"grant_id": "gnt_..."}`.

A source is a connection, and its `source_id` field holds the ID to grant on. `harborrag connections get <project_id>/<connection_id>` prints it, and so does `GET /v1/admin/projects/{project_id}/connections/{connection_id}`.

Grants only add access. A group that already holds a grant on the same target gets `409 already_exists`, whatever the role. To change a role, revoke the grant (step 7) and grant again. A group, project or source that is not in your tenant is `422 reference_not_found`, and `details.field` names which one. A project or source that is being deleted gets the same answer.

## 5. Issue a key

```bash
curl -X POST https://harborrag.example.com/v1/admin/keys \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"user_id": "<user_id>", "name": "sam-laptop", "expires_in_days": 7}'
```

Give exactly one of `user_id` and `group_id`; a group's key is for a service. The answer is `201` with `key_id`, `secret` and `expires_at`, and the header `Cache-Control: no-store`. The `secret` is shown only in this answer, so hand it to the person at once.

A lifetime over your environment's cap is `422 validation_error` with `details[].field` set to `lifetime`. An owner that is unknown or in another tenant is `422 reference_not_found` with the field `owner`.

## 6. Check what the person can see

```bash
curl "https://harborrag.example.com/v1/admin/access/explain?user_id=<user_id>&document_id=<document_id>" \
  -H "Authorization: Bearer $TOKEN"
```

The answer has `allowed`, the `grant_id` that allows it (or `null`), and the document's `labels` (`tenant_id`, `project_id`, `source_id`). Use a `document_id` from an ingestion of your tenant. An unknown user or document is `404 not_found`. The explanation reads the grants as they are now.

Then list what you created, each by ID, 20 per page. Pass `limit` (1 to 100) and the `next_cursor` of the previous page as `cursor`:

```bash
curl "https://harborrag.example.com/v1/admin/users?limit=50" -H "Authorization: Bearer $TOKEN"
```

The lists are `/v1/admin/users`, `/v1/admin/groups`, `/v1/admin/groups/<group_id>/members`, `/v1/admin/grants` (with `?group_id=`) and `/v1/admin/keys`. A key's list entry never holds its secret. A cursor is only a position: a well-formed one that matches no row of your tenant pages your tenant's rows after that position, possibly none, and a malformed one is `422`.

## 7. Take access away

Each call answers `204`.

```bash
curl -X DELETE https://harborrag.example.com/v1/admin/groups/<group_id>/members/<user_id> -H "Authorization: Bearer $TOKEN"
curl -X DELETE https://harborrag.example.com/v1/admin/grants/<grant_id> -H "Authorization: Bearer $TOKEN"
curl -X DELETE https://harborrag.example.com/v1/admin/keys/<key_id> -H "Authorization: Bearer $TOKEN"
curl -X DELETE https://harborrag.example.com/v1/admin/groups/<group_id> -H "Authorization: Bearer $TOKEN"
```

- A group can be deleted only when it has no grants, members or keys. Otherwise the answer is `409 in_use`, and `details` lists them.
- Removing a member or revoking a grant that would leave the tenant with no admin is `409 in_use`. The details name the admin groups and users.
- Revoking a key is always allowed. The key records the reason "revoked through the admin API"; the audit log records who revoked it and when.
- A revoked admin key stops working at once on the access routes: `/v1/admin/users`, `/groups`, `/grants`, `/keys` and `/access/explain`. Every other route, the other `/v1/admin` routes included, stops it only within the cache window of `HARBORRAG_ACCESS_CACHE_TTL_SECONDS`, 60 seconds at most, and a replica that has cached the key keeps accepting it for that long ([Engine Configuration](configuration/config-file-reference.md)).
- The same window applies when permission lookups fail, for example because the login in `HARBORRAG_ACCESS_DB_URL` cannot connect. Search answers `503` at once, because it reads permissions again before it returns results. The `/v1/admin` and chat session routes need no second lookup through that login, so they keep accepting a cached key until the window ends, then answer `503` too. The exception is a page of a session's messages with an answer that cites documents: it checks those documents through that login and answers `503` at once. When the whole control database is down, every route that reads it answers `503` at once.

If every admin key of the tenant has expired or been revoked, issue a new one from the CLI. `--key-name` gives the key file a new name, so the command does not meet the file of the first bootstrap:

```bash
harborrag auth bootstrap-admin --reissue --tenant DEMO --email alex.example@example.com --key-name admin-recovery --expires-in 7d
```

## Verify

- Call `GET /v1/me` with the new person's secret. The answer lists their groups and grants.
- Call `GET /v1/admin/access/explain` for that user and a document (step 6).
- If step 7 revoked the key you are calling with, call `GET /v1/admin/users` with it again. It answers `401`.

A request body with a field the route does not know is `422 validation_error` with `details` `[{"field": "body", "issue": "unknown field"}]`; the response never repeats the unknown name. A key whose grants do not reach a target gets `404 not_found`, and a key with a lower role than the route needs gets `403 forbidden`.

The [CLI Command Reference](cli-reference/commands.md) lists each of these routes and the CLI commands that cover part of them.
