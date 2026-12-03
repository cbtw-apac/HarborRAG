# Upgrading

Choose your current version and follow its guide. First-time users can start with the
[Quick Start](../../getting-started/quick-start.md). See the [changelog](../../../CHANGELOG.md)
for the full list of changes.

| Current version | Next step |
| --- | --- |
| `2.0.0a2` | [Upgrade to 2.0.0](2.0.0.md) |
| `2.0.0a1` | [Upgrade to 2.0.0a2](2.0.0a2.md) first, then [upgrade to 2.0.0](2.0.0.md) |

Releases after 2.0.0 upgrade only a control database that a 2.0.x build has migrated.
Bring a `2.0.0a1` or `2.0.0a2` deployment to 2.0.0 first. Starting a later release
against an older database stops startup and names the database's schema revision.

Each release has one guide, named after the version it upgrades to. A release with many
changes also has a reference page for detail that only some deployments need:

| Release | Guide | Reference |
| --- | --- | --- |
| 2.0.0 | [Upgrade from 2.0.0a2 to 2.0.0](2.0.0.md) | [2.0.0 upgrade reference](2.0.0-reference.md) |
| 2.0.0a2 | [Upgrade from 2.0.0a1 to 2.0.0a2](2.0.0a2.md) | |
