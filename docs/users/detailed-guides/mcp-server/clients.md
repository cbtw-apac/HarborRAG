# Connect an MCP client

Connect your assistant or IDE to HarborRAG's search and evidence tools.
Use the [MCP quick start](setup-and-integration.md) to prepare a running HarborRAG
stack with at least one indexed source and grant the reader its read-only database
and object-store access.

Every tool call runs for your HarborRAG key and reads only what its grants
cover. Get a key from your tenant's admin, or use the first key
`harborrag auth bootstrap-admin` gives; see
[Give MCP clients a HarborRAG key](server-operations.md#give-mcp-clients-a-harborrag-key).
A stdio client passes it in the server's environment and an HTTP client as its
bearer token. Keep the key out of project files, shell history, chats and
screenshots.

| Client | Local stdio | Streamable HTTP |
| --- | --- | --- |
| Claude Desktop | [Claude Desktop](#claude-desktop) | |
| Claude Code | [Claude Code](#claude-code) | |
| Cursor | [Cursor](#cursor) | [Cursor HTTP](#cursor-over-http) |
| VS Code | [VS Code](#vs-code) | [VS Code HTTP](#vs-code-over-http) |
| Codex | [Codex](#codex) | [Codex HTTP](#codex-over-http) |
| Zed | [Zed](#zed) | |
| Gemini CLI | [Gemini CLI](#gemini-cli) | |
| Another MCP client | [Stdio setup](#connect-over-stdio) | [HTTP setup](#connect-an-http-client) |

## Connect over stdio

The client starts HarborRAG on demand and exchanges MCP messages over pipes.
The launcher needs Bash and access to the Docker daemon running your stack.
Choose the command based on where the **client process** runs.

### macOS, Linux, or a client running inside WSL 2

On macOS, start Docker Desktop. On Linux, check that the user running the
client can access Docker. In WSL 2, enable Docker Desktop integration for the
distribution containing the checkout. From the checkout root, run these
commands in Terminal or a Linux shell.

```sh
docker info >/dev/null
scripts/deployment/mcp.sh --check
printf '%s/scripts/deployment/mcp.sh\n' "$(pwd -P)"
```

The check should list `whoami`. Copy the absolute path printed by the
last command into the client example below, for example
`/Users/alex/HarborRAG/scripts/deployment/mcp.sh` on macOS. Keep the entire
path in one JSON string, including any spaces.

### A native Windows client with HarborRAG in WSL 2

Run the HarborRAG quick start inside your WSL 2 distribution and enable that
distribution under **Docker Desktop → Settings → Resources → WSL Integration**.
In the WSL checkout, use `pwd -P` to find its Linux path. Then run the following
in **PowerShell**, substituting the installed distribution name and checkout
path. The second command should list the HarborRAG tools.
[Docker Desktop WSL integration](https://docs.docker.com/desktop/features/wsl/) ·
[WSL commands](https://learn.microsoft.com/en-us/windows/wsl/basic-commands).

```powershell
wsl.exe --list --verbose
wsl.exe --distribution Ubuntu --exec "/home/alex/HarborRAG/scripts/deployment/mcp.sh" --check
```

In your client's `harborrag` entry, use these launch fields. Keep the other
fields and enclosing object from the example for your client. For a CLI
registration, put the same executable and arguments after the CLI's `--`
separator. The diagnostic flag `--check` belongs only in the terminal test.

```json
{
  "command": "wsl.exe",
  "args": ["--distribution", "Ubuntu", "--exec", "/home/alex/HarborRAG/scripts/deployment/mcp.sh"],
  "env": {
    "HARBORRAG_MCP_API_KEY": "<your-harborrag-key>",
    "WSLENV": "HARBORRAG_MCP_API_KEY"
  }
}
```

`WSLENV` tells `wsl.exe` to pass `HARBORRAG_MCP_API_KEY` into the
distribution; without it the launcher inside WSL never sees the key.

For example, register a native Windows Claude Code client from PowerShell, with
your key in `$env:HARBORRAG_MCP_API_KEY` as
[Supply the key on your client machine](#supply-the-key-on-your-client-machine)
shows:

```powershell
claude mcp add --transport stdio harborrag `
  -e "HARBORRAG_MCP_API_KEY=$env:HARBORRAG_MCP_API_KEY" -e "WSLENV=HARBORRAG_MCP_API_KEY" `
  -- wsl.exe --distribution Ubuntu --exec "/home/alex/HarborRAG/scripts/deployment/mcp.sh"
```

### Give the stdio server your key

A stdio server acts for the HarborRAG key in `HARBORRAG_MCP_API_KEY` and
refuses to start without one. Set it in the `env` object of the client's
`harborrag` entry, next to `command`:

```json
{
  "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh",
  "env": {
    "HARBORRAG_MCP_API_KEY": "<your-harborrag-key>"
  }
}
```

Every JSON example below shows the same `env` object; replace the placeholder
with your key. A client registered from its CLI takes the variable through the
CLI's environment option, as the Claude Code and Codex sections show. The
launcher passes the key to the stdio server's container alone, and
`env/.env.mcp` cannot supply it.
The settings file then holds a secret, so the sections below name only the
client's user-level file: keep it in your home directory with only your user
able to read it, never in a project file.

When the key is missing, is not a HarborRAG key, or was issued for another
environment than the server's, the server
[refuses to start](server-operations.md#start-up-refusals) and the client's log
shows
`the stdio server acts for a HarborRAG key; set HARBORRAG_MCP_API_KEY in the environment the MCP client starts it with`,
`HARBORRAG_MCP_API_KEY is not a HarborRAG key`, or a line that starts
`HARBORRAG_MCP_API_KEY holds a key issued for` and names both environments.
The error never repeats the value.

### Client settings

Merge the `harborrag` entry into the client's existing settings, using the
launcher for your platform above, and add the `env` object with your key. In
settings file locations below, `~` means the home directory of the user
running the client (`$env:USERPROFILE` for a native Windows app). If you
installed the reader as a Python package, set the command to the absolute path
of `harborrag-mcp` and pass `--env-file` and the path to the operator-provided
environment file as separate arguments. See [launcher options](server-operations.md#run-the-wrapper-and-forward-server-options).

### Claude Desktop

Open **Settings → Developer → Edit Config**. On macOS, this opens
`~/Library/Application Support/Claude/claude_desktop_config.json`. On Windows,
it opens `%APPDATA%\Claude\claude_desktop_config.json`. Add the entry using
your platform's launch fields, then fully quit and reopen Claude Desktop.
[Claude Desktop local MCP setup](https://modelcontextprotocol.io/docs/develop/connect-local-servers).

```json
{
  "mcpServers": {
    "harborrag": {
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh",
      "env": {"HARBORRAG_MCP_API_KEY": "<your-harborrag-key>"}
    }
  }
}
```

### Claude Code

Register the server for the current project, with your key in
`HARBORRAG_MCP_API_KEY` as
[Supply the key on your client machine](#supply-the-key-on-your-client-machine)
shows, so the key never lands in your shell history. `-e` sets the server's
environment variable. The default `local` scope keeps the entry, key included,
in your own Claude Code configuration; do not add `--scope project`, which
shares the entry with the project. Use `/mcp` inside Claude Code to see whether
it connected. [Claude Code MCP setup](https://code.claude.com/docs/en/mcp).

```bash
claude mcp add --transport stdio harborrag \
  -e HARBORRAG_MCP_API_KEY="$HARBORRAG_MCP_API_KEY" -- \
  "/path/to/HarborRAG/scripts/deployment/mcp.sh"
```

### Cursor

Add the entry to your user file, `~/.cursor/mcp.json`. It holds your key, so
keep it out of the project's `.cursor/mcp.json`.
[Cursor MCP setup](https://cursor.com/docs/mcp).

```json
{
  "mcpServers": {
    "harborrag": {
      "type": "stdio",
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh",
      "env": {"HARBORRAG_MCP_API_KEY": "<your-harborrag-key>"}
    }
  }
}
```

### VS Code

For a new Copilot session in VS Code, add this entry to
`~/.copilot/mcp-config.json`. If you set `COPILOT_HOME`, use the `mcp-config.json`
there. Run **Chat: Open Customizations** and select **MCP Servers** to find the
server in the Copilot session.
[VS Code MCP configuration](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#configure-mcp-for-copilot).

```json
{
  "mcpServers": {
    "harborrag": {
      "type": "stdio",
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh",
      "env": {"HARBORRAG_MCP_API_KEY": "<your-harborrag-key>"},
      "tools": ["*"]
    }
  }
}
```

<details markdown="1">
<summary>Existing editor-managed MCP configuration</summary>

To maintain an editor-managed server, run **MCP: Open User Configuration**. The
entry holds your key, so keep it out of the workspace's `.vscode/mcp.json`. Add
this entry under `servers` and use **MCP: List Servers** to inspect it.
[Editor-managed configuration](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#editor-managed-configuration-for-local-harness-compatibility).

```json
{
  "servers": {
    "harborrag": {
      "type": "stdio",
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh",
      "env": {"HARBORRAG_MCP_API_KEY": "<your-harborrag-key>"}
    }
  }
}
```

</details>

### Codex

Run this in the terminal for a local Codex setup, with your key in
`HARBORRAG_MCP_API_KEY` as
[Supply the key on your client machine](#supply-the-key-on-your-client-machine)
shows, then start Codex and use `/mcp` to see the server. `--env` sets the
server's environment variable, and the command saves the entry, key included,
in your Codex configuration.
[Codex MCP setup](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).

```bash
codex mcp add harborrag --env HARBORRAG_MCP_API_KEY="$HARBORRAG_MCP_API_KEY" -- \
  "/path/to/HarborRAG/scripts/deployment/mcp.sh"
```

### Zed

Open **Settings → AI → MCP Servers** and select **Add Server → Add Local
Server**. Enter the wrapper command there or add the `context_servers` entry
to your user settings file, which the `zed: open settings file` command opens.
It holds your key, so keep it out of the project's `.zed/settings.json`.
[Zed MCP setup](https://zed.dev/docs/ai/mcp).

```json
{
  "context_servers": {
    "harborrag": {
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh",
      "args": [],
      "env": {"HARBORRAG_MCP_API_KEY": "<your-harborrag-key>"}
    }
  }
}
```

### Gemini CLI

Add the entry to your user file, `~/.gemini/settings.json`. It holds your key,
so keep it out of the project's `.gemini/settings.json`. Use `/mcp` to check
the connection.
[Gemini CLI MCP setup](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md).

```json
{
  "mcpServers": {
    "harborrag": {
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh",
      "args": [],
      "env": {"HARBORRAG_MCP_API_KEY": "<your-harborrag-key>"}
    }
  }
}
```

## Connect an HTTP client

From the checkout root, run `scripts/deployment/mcp.sh --http`. In a client that
supports **Streamable HTTP**, enter `http://127.0.0.1:8010/mcp` and set the
`Authorization` header to `Bearer <your-harborrag-key>`. Use the port and path from your
server configuration if they differ. The browser status page is at `/`, and
`/healthz` checks the process independently of your MCP credentials.

Both auth modes accept a HarborRAG key. The owner token,
`HARBORRAG_MCP_BEARER_TOKEN` in `env/.env.mcp`, also opens a session, but it
only administers the server: every tool call made with it answers
`unauthenticated: invalid API key`. In your client, use a secret prompt or an
environment-backed header. Keep literal keys out of project files, shell
history, chats, and screenshots.

Loopback means the address is local to the **client process**. A cloud agent
or an IDE running on another host cannot reach your laptop at `127.0.0.1`.
See [server security boundaries](server-operations.md#security-boundaries)
for operator guidance.

### Supply the key on your client machine

The CLI registrations in the stdio sections above, for Claude Code and Codex,
read `HARBORRAG_MCP_API_KEY` from the shell you run them in, and the HTTP
examples below read it from the client process. For HTTP, start the server in
the shell that runs HarborRAG (inside WSL 2 on Windows). On Windows, open
`http://127.0.0.1:8010/healthz` in a Windows browser to confirm the published
port is reachable before configuring the client.

Use a masked prompt in the terminal where you will run the registration command
or launch the client.
On macOS, Linux, or WSL, start **Bash** first if you use a different shell.

```bash
read -r -s -p 'HarborRAG key: ' HARBORRAG_MCP_API_KEY
printf '\n'
export HARBORRAG_MCP_API_KEY
```

For a native Windows client, use **PowerShell 7.1 or later**.
[PowerShell masked input](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.utility/read-host#-maskinput).

```powershell
$env:HARBORRAG_MCP_API_KEY = Read-Host 'HarborRAG key' -MaskInput
```

For HTTP, fully quit any existing client instance, then launch the client
from that same terminal so it inherits the variable. Repeat the prompt when
starting from a new terminal.

### Cursor over HTTP

Make `HARBORRAG_MCP_API_KEY` available in the environment that launches Cursor.
Merge this entry into `mcp.json`, or replace your `harborrag` stdio entry to
switch transports. [Cursor MCP settings](https://cursor.com/docs/mcp).

```json
{
  "mcpServers": {
    "harborrag": {
      "url": "http://127.0.0.1:8010/mcp",
      "headers": {
        "Authorization": "Bearer ${env:HARBORRAG_MCP_API_KEY}"
      }
    }
  }
}
```

### VS Code over HTTP

Add this entry to your Copilot `mcp-config.json` and provide
`HARBORRAG_MCP_API_KEY` in the environment where the Copilot session runs.
[VS Code MCP environment variables](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#environment-variable-references).

```json
{
  "mcpServers": {
    "harborrag": {
      "type": "http",
      "url": "http://127.0.0.1:8010/mcp",
      "headers": {
        "Authorization": "Bearer ${HARBORRAG_MCP_API_KEY}"
      },
      "tools": ["*"]
    }
  }
}
```

### Codex over HTTP

After setting the key in your client shell, register the URL from Bash or
PowerShell. Start Codex from that shell and use `/mcp` to check the connection.
[Codex Streamable HTTP configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).

```sh
codex mcp add harborrag-http --url http://127.0.0.1:8010/mcp --bearer-token-env-var HARBORRAG_MCP_API_KEY
```

## Verify the connection

1. Open the client's MCP tool list and find `whoami` on the `harborrag`
   server (or the name you registered).
2. Ask the assistant to run HarborRAG's `whoami`. It returns your key's
   `principal_id`, `tenant_id`, `group_ids` and `grants`.
3. Ask it to run `list_sources`, and check that the source you ingested is
   listed. The list holds the sources your grants reach that hold labelled
   published documents.
4. Ask a question about that source and have the assistant call `vector_search`
   followed by `fetch_evidence` for citations.

### Troubleshoot a connection

| What you see | What to check |
| --- | --- |
| Stdio server missing or exits | From the checkout root, run `scripts/deployment/mcp.sh --check`. If it lists tools, check the client log for an incorrect command path or lack of Docker access. Restart the client after changing its configuration. |
| The macOS app reports `docker: command not found` | Run `command -v docker` in Terminal. Include its directory in the launcher’s `PATH` in the client settings, or use the HTTP setup with the server started from Terminal. |
| Windows reports a missing command or file | Run the PowerShell `wsl.exe` check above. Match the distribution name and the absolute path from inside that distribution, then restart the client. |
| HTTP connection refused | Confirm the wrapper started and `http://127.0.0.1:8010/healthz` responds on the client machine. See [startup diagnostics](server-operations.md#checks-before-the-http-server-starts). |
| Stdio server exits naming `HARBORRAG_MCP_API_KEY` | Set your HarborRAG key in the `env` object of the client's entry, as [Give the stdio server your key](#give-the-stdio-server-your-key) shows, then restart the client. |
| HTTP rejects authentication with `401` | Check that the client sends `Authorization: Bearer <your-harborrag-key>` to `/mcp`. A missing, malformed, unknown, revoked or expired key gets the same answer. |
| HTTP answers `503` with a `Retry-After` header | Too many keys were waiting to be checked. Your key was not rejected: send the request again after the delay. |
| A tool answers `unauthenticated: invalid API key` | The call ran without a usable key, or with the owner token. Present your HarborRAG key. |
| A tool answers `not_found: not found` | The `tenant_id` names a tenant your grants do not reach, or a `vector_search` `project_ids` or `source_ids` value names a project or source outside them. Leave `tenant_id` out to use your own tenant, run `whoami` to see your tenant and grants, and take the `labels` IDs from `list_sources`. |
| A tool answers `unavailable: permissions could not be read; retry later` | The server cannot read the permission store. Ask the operator to run `harborrag-mcp --http --preflight`; see [startup diagnostics](server-operations.md#checks-before-the-http-server-starts). |
| `vector_search` returns no hits | Run `list_sources`. A source missing from it is outside your grants, or has no labelled published documents yet, for example while an upgraded deployment still waits for its labels backfill. |

See the [MCP tool reference](README.md) for arguments, defaults, and the full
search-to-evidence workflow.
