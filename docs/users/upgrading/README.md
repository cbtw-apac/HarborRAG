# Upgrading

Choose your current version and follow its guide. First-time users can start with the
[Quick Start](../../getting-started/quick-start.md). See the [changelog](../../../CHANGELOG.md)
for the full list of changes.

| Current version | Next step |
| --- | --- |
| `2.0.1` | [Upgrade to 2.1.0](2.1.0.md) |
| `2.0.0` | [Upgrade straight to 2.1.0](#from-200-straight-to-210) |
| `2.0.0a2` | [Upgrade to 2.0.0](2.0.0.md), then [upgrade straight to 2.1.0](#from-200-straight-to-210) |
| `2.0.0a1` | [Upgrade to 2.0.0a2](2.0.0a2.md) first, then [upgrade to 2.0.0](2.0.0.md) |

Each release has one guide, named after the version it upgrades to. A release with many
changes also has a reference page for detail that only some deployments need:

| Release | Guide | Reference |
| --- | --- | --- |
| 2.1.0 | [Upgrade from 2.0.1 to 2.1.0](2.1.0.md) | |
| 2.0.1 | [Upgrade from 2.0.0 to 2.0.1](2.0.1.md) | |
| 2.0.0 | [Upgrade from 2.0.0a2 to 2.0.0](2.0.0.md) | [2.0.0 upgrade reference](2.0.0-reference.md) |
| 2.0.0a2 | [Upgrade from 2.0.0a1 to 2.0.0a2](2.0.0a2.md) | |

## From 2.0.0 straight to 2.1.0

Read both guides before you start anything, because the first 2.1.0 API that starts applies
the migrations of both releases:

1. Finish *Before you upgrade* in [the 2.0.1 guide](2.0.1.md#1-before-you-upgrade), then in
   [the 2.1.0 guide](2.1.0.md#1-before-you-upgrade).
2. Upgrade the services once, in
   [the order of the 2.1.0 guide](2.1.0.md#2-upgrade-the-services-in-order). From the order in
   the 2.0.1 guide you need only the step that sets the MCP server's passwords: run
   `scripts/deployment/dev.sh mcp-access` after the API has migrated the database and before
   you start the MCP server. `dev.sh up` and `dev.sh api` do it for you.
3. Read [After you upgrade](2.0.1.md#3-after-you-upgrade) in the 2.0.1 guide, then the rest of
   the 2.1.0 guide.
