# Connect an MCP client

Connect your assistant or IDE to HarborRAG's search, evidence, and graph tools.
Use the [MCP quick start](setup-and-integration.md) to prepare a running HarborRAG
stack with at least one indexed source and grant the reader its read-only database
and object-store access.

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

If your client runs on Windows itself, start with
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

Register the server for the current project. Use `/mcp` inside Claude Code to
see whether it connected. [Claude Code MCP setup](https://code.claude.com/docs/en/mcp).

```bash
claude mcp add --transport stdio harborrag -- \
  "/path/to/HarborRAG/scripts/deployment/mcp.sh"
```

### Cursor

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

Run this in the terminal for a local Codex setup, then start Codex and use `/mcp`
to see the server. The command saves the entry in your Codex configuration.
[Codex MCP setup](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).

```bash
codex mcp add harborrag -- "/path/to/HarborRAG/scripts/deployment/mcp.sh"
```

### Zed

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

From the checkout root, run `scripts/deployment/mcp.sh --http`. In a client that
supports **Streamable HTTP**, enter `http://127.0.0.1:8010/mcp` and set the
`Authorization` header to `Bearer <token>`. Use the port and path from your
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

### Supply the token on your client machine

The HTTP examples below read `HARBORRAG_MCP_TOKEN` from the client process.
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
| Windows reports a missing command or file, or Claude Desktop on Windows shows `Server disconnected` | Check that `command` is `wsl.exe` and not the path to `mcp.sh`. Run the PowerShell `wsl.exe` check above. Match the distribution name and the absolute path from inside that distribution, then restart the client. |
| HTTP connection refused | Confirm the wrapper started and `http://127.0.0.1:8010/healthz` responds on the client machine. See [startup diagnostics](server-operations.md#checks-before-the-http-server-starts). |
| HTTP rejects authentication | Check that the client sends `Authorization: Bearer <token>` to `/mcp` and that the credential matches the server's auth mode. |
| The tool connects but `sources` is empty | Check that the tenant matches your credential and that the source is published and readable under the [corpus access policy](server-operations.md#shared-corpus-access). |

See the [MCP tool reference](README.md) for arguments, defaults, and the full
search-to-evidence workflow.
