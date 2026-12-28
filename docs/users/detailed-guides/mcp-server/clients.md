# Connect an MCP client

Connect your assistant or IDE to HarborRAG's search, evidence, and graph tools.
Use the [MCP quick start](setup-and-integration.md) to prepare a running HarborRAG
stack with at least one indexed source and grant the reader its read-only database
and object-store access.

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
It needs no token or reader key. Those apply only to [HTTP](#connect-an-http-client).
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

The check should list `list_sources`. Copy the absolute path printed by the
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
  "args": ["--distribution", "Ubuntu", "--exec", "/home/alex/HarborRAG/scripts/deployment/mcp.sh"]
}
```

For example, register a native Windows Claude Code client from PowerShell:

```powershell
claude mcp add --transport stdio harborrag '--' wsl.exe --distribution Ubuntu --exec "/home/alex/HarborRAG/scripts/deployment/mcp.sh"
```

### Client settings

Merge the `harborrag` entry into the client's existing settings, using the
launcher for your platform above. In settings file locations below, `~` means
the home directory of the user running the client (`$env:USERPROFILE` for a
native Windows app). If you installed the reader as a
Python package, set the command to the absolute path of `harborrag-mcp` and
pass `--env-file` and the path to the operator-provided environment file as
separate arguments. See [launcher options](server-operations.md#run-the-wrapper-and-forward-server-options).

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
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh"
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
      "args": ["--distribution", "Ubuntu", "--exec", "/home/alex/HarborRAG/scripts/deployment/mcp.sh"]
    }
  }
}
```

### Claude Code

This entry uses stdio. For HTTP, see [Claude Code over HTTP](#claude-code-over-http).

Register the server for the current project. Use `/mcp` inside Claude Code to
see whether it connected. [Claude Code MCP setup](https://code.claude.com/docs/en/mcp).

```bash
claude mcp add --transport stdio harborrag -- \
  "/path/to/HarborRAG/scripts/deployment/mcp.sh"
```

### Cursor

This entry uses stdio. For HTTP, see [Cursor over HTTP](#cursor-over-http).

Add the entry to `~/.cursor/mcp.json` or to the project's `.cursor/mcp.json`.
[Cursor MCP setup](https://cursor.com/docs/mcp).

```json
{
  "mcpServers": {
    "harborrag": {
      "type": "stdio",
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh"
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
      "tools": ["*"]
    }
  }
}
```

<details markdown="1">
<summary>Existing editor-managed MCP configuration</summary>

To maintain an editor-managed server, run **MCP: Open User Configuration** or
edit the workspace's `.vscode/mcp.json`. Add this entry under `servers` and use
**MCP: List Servers** to inspect it.
[Editor-managed configuration](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#_editor-managed-configuration-for-local-harness-compatibility).

```json
{
  "servers": {
    "harborrag": {
      "type": "stdio",
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh"
    }
  }
}
```

</details>

### Codex

This entry uses stdio. For HTTP, see [Codex over HTTP](#codex-over-http).

Run this in the terminal for a local Codex setup, then start Codex and use `/mcp`
to see the server. The command saves the entry in your Codex configuration.
[Codex MCP setup](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).

```bash
codex mcp add harborrag -- "/path/to/HarborRAG/scripts/deployment/mcp.sh"
```

### Zed

This entry uses stdio. For HTTP, see [Zed over HTTP](#zed-over-http).

Open **Settings → AI → MCP Servers** and select **Add Server → Add Local
Server**. Enter the wrapper command there or add the `context_servers` entry
in the settings file. [Zed MCP setup](https://zed.dev/docs/ai/mcp).

```json
{
  "context_servers": {
    "harborrag": {
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh",
      "args": []
    }
  }
}
```

### Gemini CLI

This entry uses stdio. For HTTP, see [Gemini CLI over HTTP](#gemini-cli-over-http).

Add the entry to `~/.gemini/settings.json` or to the project's
`.gemini/settings.json`. Use `/mcp` to check the connection.
[Gemini CLI MCP setup](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md).

```json
{
  "mcpServers": {
    "harborrag": {
      "command": "/path/to/HarborRAG/scripts/deployment/mcp.sh",
      "args": []
    }
  }
}
```

## Connect an HTTP client

You start the server once, and each client connects to its URL with a bearer
token. From the checkout root, run:

```bash
scripts/deployment/mcp.sh --http
```

In a client that supports **Streamable HTTP**, enter `http://127.0.0.1:8010/mcp`
and set the `Authorization` header to `Bearer <token>`. Use the port and path from your
server configuration if they differ. The browser status page is at `/`, and
`/healthz` checks the process independently of your MCP credentials.

For your own local server in its default auth mode, use the value of
`HARBORRAG_MCP_BEARER_TOKEN` in `env/.env.mcp`. For other readers, use an issued
[tenant-bound reader key](server-operations.md#tenant-bound-reader-keys-and-shared-corpus-access)
with the server in `api_key` mode. In your client, use a secret prompt or an
environment-backed header. Keep literal tokens out of project files, shell
history, chats, and screenshots.

Loopback means the address is local to the **client process**. A cloud agent
or an IDE running on another host cannot reach your laptop at `127.0.0.1`.
See [server security boundaries](server-operations.md#security-boundaries)
for operator guidance.

### Get the bearer token

1. Find `HARBORRAG_MCP_BEARER_TOKEN` in `env/.env.mcp`. The Quick Start
   generates its value. If it is blank, run `scripts/deployment/dev.sh bootstrap`
   to generate one. A token you choose yourself needs at least 32 bytes.
2. If you changed the token, run `scripts/deployment/mcp.sh --http` again. The
   server reads the token only when it starts.
3. From the checkout root, check that the running server accepts it:

   ```bash
   token="$(sed -n 's/^HARBORRAG_MCP_BEARER_TOKEN=//p' env/.env.mcp)"
   curl -s -o /dev/null -w '%{http_code}\n' \
     -H "Authorization: Bearer $token" http://127.0.0.1:8010/api/tools
   ```

   `200` means that the server accepts the token, and `401` that it refuses it.

### Supply the token on your client machine

`HARBORRAG_MCP_BEARER_TOKEN` is the server's setting. The examples below use a
second variable, `HARBORRAG_MCP_TOKEN`, to give the client the same value, or a
reader key.

- **Claude Code, Cursor, VS Code, Codex and Gemini CLI** read
  `HARBORRAG_MCP_TOKEN` from their own environment, so their settings hold only
  the variable's name. Set it as shown below.
- **Claude Desktop and Zed** need the token itself in their settings file. Skip
  the prompts below. Use only your personal settings file, and never commit or
  share it.

If your client already has a stdio entry named `harborrag`, replace it instead of
keeping both. For Claude Code and Codex, which register the HTTP server as
`harborrag-http`, run `claude mcp remove harborrag` or
`codex mcp remove harborrag` first.

Start the server in the shell that runs HarborRAG (inside WSL 2 on Windows).
On Windows, open `http://127.0.0.1:8010/healthz` in a Windows browser to
confirm the published port is reachable before configuring the client.

Use a masked prompt in the terminal where you will launch the client.
On macOS, Linux, or WSL, start **Bash** first if you use a different shell.

```bash
read -r -s -p 'HarborRAG MCP token: ' HARBORRAG_MCP_TOKEN
printf '\n'
export HARBORRAG_MCP_TOKEN
```

For a native Windows client, use **PowerShell 7.1 or later**.
[PowerShell masked input](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.utility/read-host#-maskinput).

```powershell
$env:HARBORRAG_MCP_TOKEN = Read-Host 'HarborRAG MCP token' -MaskInput
```

Fully quit any existing client instance, then launch the client from that
same terminal so it inherits the variable. Repeat the prompt when starting
from a new terminal.

### Claude Desktop over HTTP

Claude Desktop starts each server in `claude_desktop_config.json` as a command,
so it needs a small bridge program to reach an HTTP server. A custom connector
does not work here: it connects from Anthropic's cloud, which cannot reach
`127.0.0.1` on your machine.
[Claude custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

The example uses [`mcp-remote`](https://github.com/punkpeye/mcp-remote), a
third-party bridge. If you do not need HTTP, the [stdio setup](#claude-desktop)
works without a bridge or a token.

1. Install Node.js 20.18.1 or later on the system that runs Claude Desktop. On
   Windows, install it in Windows itself; Node.js inside WSL is not enough.
2. Open `claude_desktop_config.json` as described in
   [Claude Desktop](#claude-desktop) and add the entry for your platform.

   On macOS or Linux, replace `<token>` with your token and keep the word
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
           "AUTH_HEADER": "Bearer <token>"
         }
       }
     }
   }
   ```

   On Windows, replace `<Paste token>` with your token alone, without the word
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
           "HARBORRAG_TOKEN": "<Paste token>"
         }
       }
     }
   }
   ```

3. Fully quit and reopen Claude Desktop.

Windows needs `cmd /c` because `npx` is a script there (`npx.cmd`), which an app
may not be able to start directly. Keep `${AUTH_HEADER}` and `${HARBORRAG_TOKEN}`
as they are: the bridge fills them in from `env`. Keep the URL on `127.0.0.1` too.
With `--allow-http`, the bridge would also send your token unencrypted to another
machine.

`mcp-remote@latest` runs the newest release of the bridge. The bridge handles your
token, so to review a release before you use it, replace `latest` with a version
number, such as `0.19.1`.

### Claude Code over HTTP

After setting the token in your client shell, register the URL. The same command
works in Bash and PowerShell. Start Claude Code from that shell and use `/mcp` to
check the connection. [Claude Code MCP setup](https://code.claude.com/docs/en/mcp).

```sh
claude mcp add --transport http harborrag-http http://127.0.0.1:8010/mcp --header 'Authorization: Bearer ${HARBORRAG_MCP_TOKEN}'
```

Keep the single quotes. With them, Claude Code saves the variable's name and
reads the token when it connects. With double quotes, the shell replaces the
variable before Claude Code sees it.

### Cursor over HTTP

Make `HARBORRAG_MCP_TOKEN` available in the environment that launches Cursor.
Merge this entry into `mcp.json`, or replace your `harborrag` stdio entry to
switch transports. [Cursor MCP settings](https://cursor.com/docs/mcp).

```json
{
  "mcpServers": {
    "harborrag": {
      "url": "http://127.0.0.1:8010/mcp",
      "headers": {
        "Authorization": "Bearer ${env:HARBORRAG_MCP_TOKEN}"
      }
    }
  }
}
```

### VS Code over HTTP

Add this entry to your Copilot `mcp-config.json` and provide
`HARBORRAG_MCP_TOKEN` in the environment where the Copilot session runs.
[VS Code MCP environment variables](https://code.visualstudio.com/docs/agents/reference/mcp-configuration#_environment-variable-references).

```json
{
  "mcpServers": {
    "harborrag": {
      "type": "http",
      "url": "http://127.0.0.1:8010/mcp",
      "headers": {
        "Authorization": "Bearer ${HARBORRAG_MCP_TOKEN}"
      },
      "tools": ["*"]
    }
  }
}
```

### Codex over HTTP

After setting the token in your client shell, register the URL from Bash or
PowerShell. Start Codex from that shell and use `/mcp` to check the connection.
[Codex Streamable HTTP configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).

```sh
codex mcp add harborrag-http --url http://127.0.0.1:8010/mcp --bearer-token-env-var HARBORRAG_MCP_TOKEN
```

### Zed over HTTP

Open **Settings → AI → MCP Servers** and select **Add Server → Add Remote
Server**, or add this entry to your user settings file. Replace `<token>` with
your token. [Zed MCP setup](https://zed.dev/docs/ai/mcp).

```json
{
  "context_servers": {
    "harborrag": {
      "url": "http://127.0.0.1:8010/mcp",
      "headers": {
        "Authorization": "Bearer <token>"
      }
    }
  }
}
```

Zed does not replace environment variables in `headers`, so the entry holds the
token itself. Keep it out of a project's `.zed/settings.json`. Without the
header, Zed asks you to sign in with OAuth, which HarborRAG does not offer.

### Gemini CLI over HTTP

Add this entry to `~/.gemini/settings.json`, then start Gemini CLI from the shell
where you set the token. Use `/mcp` to check the connection.
[Gemini CLI MCP setup](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md).

```json
{
  "mcpServers": {
    "harborrag": {
      "httpUrl": "http://127.0.0.1:8010/mcp",
      "headers": {
        "Authorization": "Bearer ${HARBORRAG_MCP_TOKEN}"
      }
    }
  }
}
```

Use `httpUrl`, not `url`. In Gemini CLI, `url` selects SSE, which HarborRAG does
not serve.

## Verify the connection

1. Open the client's MCP tool list and find `list_sources` on the `harborrag`
   server (or the name you registered).
2. Ask the assistant to run HarborRAG's `list_sources` for tenant `DEFAULT`.
   Substitute the tenant that holds your source if you use another one. The tool returns a
   `sources` array. Look for the source you ingested.
3. Ask a question about that source and have the assistant call `vector_search`
   followed by `fetch_evidence` for citations.

### Troubleshoot a connection

| What you see | What to check |
| --- | --- |
| Stdio server missing or exits | From the checkout root, run `scripts/deployment/mcp.sh --check`. If it lists tools, check the client log for an incorrect command path or lack of Docker access. Restart the client after changing its configuration. |
| The macOS app reports `docker: command not found` | Run `command -v docker` in Terminal. Include its directory in the launcher’s `PATH` in the client settings, or use the HTTP setup with the server started from Terminal. |
| Windows reports a missing command or file, or Claude Desktop on Windows shows `Server disconnected` with the stdio entry | Check that `command` is `wsl.exe` and not the path to `mcp.sh`. Run the PowerShell `wsl.exe` check above. Match the distribution name and the absolute path from inside that distribution, then restart the client. |
| Claude Desktop shows `Server disconnected` with the [HTTP entry](#claude-desktop-over-http) | The bridge exits when it cannot connect. On the system that runs Claude Desktop, check that `http://127.0.0.1:8010/healthz` responds and that `npx --version` works in a terminal. Then [check the token](#get-the-bearer-token): when the server refuses it, the client log shows `401` and `invalid_token` with the macOS and Linux entry, or `Dynamic Client Registration rejected (HTTP 404)` with the Windows entry. On Windows, also check that `command` is `cmd`. |
| HTTP connection refused | Confirm the wrapper started and `http://127.0.0.1:8010/healthz` responds on the client machine. See [startup diagnostics](server-operations.md#checks-before-the-http-server-starts). |
| HTTP rejects authentication | Check that the client sends `Authorization: Bearer <token>` to `/mcp` and that the credential matches the server's auth mode. [Check the token](#get-the-bearer-token) outside the client. If the client reads `HARBORRAG_MCP_TOKEN`, start it from the shell where you set that variable. |
| The tool connects but `sources` is empty | Check that the tenant matches your credential and that the source is published and readable under the [corpus access policy](server-operations.md#shared-corpus-access). |

See the [MCP tool reference](README.md) for arguments, defaults, and the full
search-to-evidence workflow.
