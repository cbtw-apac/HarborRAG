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
| Claude Desktop | [Claude Desktop](#claude-desktop) | [Claude Desktop HTTP](#claude-desktop-over-http) |
| Claude Code | [Claude Code](#claude-code) | [Claude Code HTTP](#claude-code-over-http) |
| Cursor | [Cursor](#cursor) | [Cursor HTTP](#cursor-over-http) |
| VS Code | [VS Code](#vs-code) | [VS Code HTTP](#vs-code-over-http) |
| Codex | [Codex](#codex) | [Codex HTTP](#codex-over-http) |
| Zed | [Zed](#zed) | [Zed HTTP](#zed-over-http) |
| Gemini CLI | [Gemini CLI](#gemini-cli) | [Gemini CLI HTTP](#gemini-cli-over-http) |
| Another MCP client | [Stdio setup](#connect-over-stdio) | [HTTP setup](#connect-an-http-client) |

HarborRAG serves these two transports only. It has no SSE endpoint.
[Choose a transport](setup-and-integration.md#choose-a-transport) compares them.

If your client runs on Windows itself and you use stdio, start with
[A native Windows client](#a-native-windows-client-with-harborrag-in-wsl-2).
Windows cannot launch `mcp.sh`, so replace that command in the stdio examples
with the `wsl.exe` launch fields shown there.

## Connect over stdio

The client starts HarborRAG on demand and exchanges MCP messages over pipes.
It needs your HarborRAG key in its environment; see
[Give the stdio server your key](#give-the-stdio-server-your-key).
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
In the WSL checkout, use `pwd -P` to find its Linux path. A checkout on a
Windows drive has one too: `C:\HarborRAG` is `/mnt/c/HarborRAG`. Then run the
following in **PowerShell**, substituting the installed distribution name and
checkout path. The second command should list the HarborRAG tools.
[Docker Desktop WSL integration](https://docs.docker.com/desktop/features/wsl/) ·
[WSL commands](https://learn.microsoft.com/en-us/windows/wsl/basic-commands).

```powershell
wsl.exe --list --verbose
wsl.exe --distribution Ubuntu --exec "/home/alex/HarborRAG/scripts/deployment/mcp.sh" --check
```

In your client's `harborrag` entry, use these launch fields. Keep the other
fields and enclosing object from the example for your client. For a CLI
registration, put the same executable and arguments after the CLI's `--`
separator. In PowerShell, write it as `'--'`: a CLI installed with npm never
receives a bare `--`. The diagnostic flag `--check` belongs only in the
terminal test.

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
  '--' wsl.exe --distribution Ubuntu --exec "/home/alex/HarborRAG/scripts/deployment/mcp.sh"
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

This entry uses stdio. For HTTP, see [Claude Desktop over HTTP](#claude-desktop-over-http).

Open **Settings → Desktop app → Extensions** and select **Edit config** under
**Local MCP servers**. Some versions have the button under **Settings →
Developer** instead. Edit the `claude_desktop_config.json` it opens. On macOS,
that is `~/Library/Application Support/Claude/claude_desktop_config.json`. On
Windows, the folder depends on how Claude Desktop was installed. Add the entry
for your platform, then fully quit and reopen Claude Desktop.
[Claude Desktop local MCP setup](https://modelcontextprotocol.io/docs/develop/connect-local-servers).

On macOS or Linux, use the absolute path to the launcher:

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

On Windows, first run the
[PowerShell check](#a-native-windows-client-with-harborrag-in-wsl-2), then use
the distribution name and Linux path that worked there:

```json
{
  "mcpServers": {
    "harborrag": {
      "command": "wsl.exe",
      "args": ["--distribution", "Ubuntu", "--exec", "/home/alex/HarborRAG/scripts/deployment/mcp.sh"],
      "env": {
        "HARBORRAG_MCP_API_KEY": "<your-harborrag-key>",
        "WSLENV": "HARBORRAG_MCP_API_KEY"
      }
    }
  }
}
```

### Claude Code

This entry uses stdio. For HTTP, see [Claude Code over HTTP](#claude-code-over-http).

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

This entry uses stdio. For HTTP, see [Cursor over HTTP](#cursor-over-http).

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

This entry uses stdio. For HTTP, see [VS Code over HTTP](#vs-code-over-http).

For a new Copilot session in VS Code, add this entry to
`~/.copilot/mcp-config.json`. If you set `COPILOT_HOME`, use the `mcp-config.json`
there. Run **Chat: Open Customizations** and select **MCP Servers** to find the
server in the Copilot session.
[VS Code MCP configuration](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#_configure-mcp-for-copilot).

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
[Editor-managed configuration](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#_editor-managed-configuration-for-local-harness-compatibility).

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

This entry uses stdio. For HTTP, see [Codex over HTTP](#codex-over-http).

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

This entry uses stdio. For HTTP, see [Zed over HTTP](#zed-over-http).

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

This entry uses stdio. For HTTP, see [Gemini CLI over HTTP](#gemini-cli-over-http).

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

You start the server once, and each client connects to its URL with a HarborRAG
key as its bearer token. From the checkout root, run:

```bash
scripts/deployment/mcp.sh --http
```

In a client that supports **Streamable HTTP**, enter `http://127.0.0.1:8010/mcp`
and set the `Authorization` header to `Bearer <your-harborrag-key>`. Use the port and path from your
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

The examples in this guide read your key from `HARBORRAG_MCP_API_KEY` on the
client machine, where the client allows it:

- **Claude Code, Cursor, VS Code, Codex and Gemini CLI** over HTTP read
  `HARBORRAG_MCP_API_KEY` from their own environment, so their settings hold only
  the variable's name. Set it as shown below.
- **Claude Desktop and Zed** over HTTP need the key itself in their settings file.
  Skip the prompts below. Use only your personal settings file, and never commit
  or share it.
- **The CLI registrations in the stdio sections above**, for Claude Code and Codex,
  read the variable from the shell you run them in and save the key in the client's
  configuration.

If your client already has a stdio entry named `harborrag`, replace it instead of
keeping both. For Claude Code and Codex, which register the HTTP server as
`harborrag-http`, run `claude mcp remove harborrag` or
`codex mcp remove harborrag` first.

For HTTP, start the server in the shell that runs HarborRAG (inside WSL 2 on
Windows). On Windows, open `http://127.0.0.1:8010/healthz` in a Windows browser to
confirm the published port is reachable before configuring the client.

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

### Check your key

Before you configure an HTTP client, check that the running server accepts the key.
In the Bash terminal where you set `HARBORRAG_MCP_API_KEY`, run:

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $HARBORRAG_MCP_API_KEY" http://127.0.0.1:8010/api/tools
```

`200` means that the server accepts the key, and `401` that it refuses it.

### Claude Desktop over HTTP

Claude Desktop starts each server in `claude_desktop_config.json` as a command,
so it needs a small bridge program to reach an HTTP server. A custom connector
does not work here: it connects from Anthropic's cloud, which cannot reach
`127.0.0.1` on your machine.
[Claude custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

The example uses [`mcp-remote`](https://github.com/punkpeye/mcp-remote), a
third-party bridge. If you do not need HTTP, the [stdio setup](#claude-desktop)
works without a bridge.

1. Install Node.js 20.18.1 or later on the system that runs Claude Desktop. On
   Windows, install it in Windows itself; Node.js inside WSL is not enough.
2. Open `claude_desktop_config.json` as described in
   [Claude Desktop](#claude-desktop) and add the entry for your platform.

   On macOS or Linux, replace `<your-harborrag-key>` with your key and keep the word
   `Bearer`:

   ```json
   {
     "mcpServers": {
       "harborrag": {
         "command": "npx",
         "args": [
           "-y",
           "mcp-remote@0.19.1",
           "http://127.0.0.1:8010/mcp",
           "--transport",
           "http-only",
           "--no-oauth",
           "--header",
           "Authorization:${AUTH_HEADER}"
         ],
         "env": {
           "AUTH_HEADER": "Bearer <your-harborrag-key>"
         }
       }
     }
   }
   ```

   On Windows, replace `<your-harborrag-key>` with your key alone, without the word
   `Bearer`:

   ```json
   {
     "mcpServers": {
       "harborrag": {
         "command": "cmd",
         "args": [
           "/c",
           "npx",
           "-y",
           "mcp-remote@latest",
           "http://127.0.0.1:8010/mcp",
           "--allow-http",
           "--header",
           "Authorization: Bearer ${HARBORRAG_TOKEN}"
         ],
         "env": {
           "HARBORRAG_TOKEN": "<your-harborrag-key>"
         }
       }
     }
   }
   ```

3. Fully quit and reopen Claude Desktop.

Windows needs `cmd /c` because `npx` is a script there (`npx.cmd`), which an app
may not be able to start directly. Keep `${AUTH_HEADER}` and `${HARBORRAG_TOKEN}`
as they are: the bridge fills them in from `env`. Keep the URL on `127.0.0.1` too.
With `--allow-http`, the bridge would also send your key unencrypted to another
machine.

`mcp-remote@latest` runs the newest release of the bridge. The bridge handles your
key, so to review a release before you use it, replace `latest` with a version
number, such as `0.19.1`.

### Claude Code over HTTP

After setting the key in your client shell, register the URL. The same command
works in Bash and PowerShell. Start Claude Code from that shell and use `/mcp` to
check the connection. [Claude Code MCP setup](https://code.claude.com/docs/en/mcp).

```sh
claude mcp add --transport http harborrag-http http://127.0.0.1:8010/mcp --header 'Authorization: Bearer ${HARBORRAG_MCP_API_KEY}'
```

Keep the single quotes. With them, Claude Code saves the variable's name and
reads the key when it connects. With double quotes, the shell replaces the
variable before Claude Code sees it.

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
[VS Code MCP environment variables](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#_environment-variable-references).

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

### Zed over HTTP

Open **Settings → AI → MCP Servers** and select **Add Server → Add Remote
Server**, or add this entry to your user settings file. Replace
`<your-harborrag-key>` with your key. [Zed MCP setup](https://zed.dev/docs/ai/mcp).

```json
{
  "context_servers": {
    "harborrag": {
      "url": "http://127.0.0.1:8010/mcp",
      "headers": {
        "Authorization": "Bearer <your-harborrag-key>"
      }
    }
  }
}
```

Zed does not replace environment variables in `headers`, so the entry holds the
key itself. Keep it out of a project's `.zed/settings.json`. Without the
header, Zed asks you to sign in with OAuth, which HarborRAG does not offer.

### Gemini CLI over HTTP

Add this entry to `~/.gemini/settings.json`, then start Gemini CLI from the shell
where you set the key. Use `/mcp` to check the connection.
[Gemini CLI MCP setup](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md).

```json
{
  "mcpServers": {
    "harborrag": {
      "httpUrl": "http://127.0.0.1:8010/mcp",
      "headers": {
        "Authorization": "Bearer ${HARBORRAG_MCP_API_KEY}"
      }
    }
  }
}
```

Use `httpUrl`, not `url`. In Gemini CLI, `url` selects SSE, which HarborRAG does
not serve.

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
| Windows reports a missing command or file, or Claude Desktop on Windows shows `Server disconnected` with the stdio entry | Check that `command` is `wsl.exe` and not the path to `mcp.sh`. Run the PowerShell `wsl.exe` check above. Match the distribution name and the absolute path from inside that distribution, then restart the client. |
| Claude Desktop shows `Server disconnected` with the [HTTP entry](#claude-desktop-over-http) | The bridge exits when it cannot connect. On the system that runs Claude Desktop, check that `http://127.0.0.1:8010/healthz` responds and that `npx --version` works in a terminal. Then [check your key](#check-your-key): when the server refuses it, the client log shows `401` and `invalid_token` with the macOS and Linux entry, or `Dynamic Client Registration rejected (HTTP 404)` with the Windows entry. On Windows, also check that `command` is `cmd`. |
| HTTP connection refused | Confirm the wrapper started and `http://127.0.0.1:8010/healthz` responds on the client machine. See [startup diagnostics](server-operations.md#checks-before-the-http-server-starts). |
| Stdio server exits naming `HARBORRAG_MCP_API_KEY` | Set your HarborRAG key in the `env` object of the client's entry, as [Give the stdio server your key](#give-the-stdio-server-your-key) shows, then restart the client. |
| HTTP rejects authentication with `401` | Check that the client sends `Authorization: Bearer <your-harborrag-key>` to `/mcp`. A missing, malformed, unknown, revoked or expired key gets the same answer. [Check your key](#check-your-key) outside the client. If the client reads `HARBORRAG_MCP_API_KEY`, start it from the shell where you set that variable. |
| HTTP answers `503` with a `Retry-After` header | Too many keys were waiting to be checked. Your key was not rejected: send the request again after the delay. |
| A tool answers `unauthenticated: invalid API key` | The call ran without a usable key, or with the owner token. Present your HarborRAG key. |
| A tool answers `not_found: not found` | The `tenant_id` names a tenant your grants do not reach, or a `vector_search` `project_ids` or `source_ids` value names a project or source outside them. Leave `tenant_id` out to use your own tenant, run `whoami` to see your tenant and grants, and take the `labels` IDs from `list_sources`. |
| A tool answers `unavailable: permissions could not be read; retry later` | The server cannot read the permission store. Ask the operator to run `harborrag-mcp --http --preflight`; see [startup diagnostics](server-operations.md#checks-before-the-http-server-starts). |
| `vector_search` returns no hits | Run `list_sources`. A source missing from it is outside your grants, or has no labelled published documents yet, for example while an upgraded deployment still waits for its labels backfill. |

See the [MCP tool reference](README.md) for arguments, defaults, and the full
search-to-evidence workflow.
