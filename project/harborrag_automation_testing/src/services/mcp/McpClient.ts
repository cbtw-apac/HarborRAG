import type { APIRequestContext } from '@playwright/test';

/**
 * Minimal MCP client over Streamable HTTP (JSON-RPC 2.0). Uses Playwright's request context,
 * so no global fetch is needed. Read-only use: initialize, list/call tools.
 */

type JsonRpcResponse = { result?: unknown; error?: unknown };

function parseEventStream(text: string): JsonRpcResponse {
  const data = text
    .split('\n')
    .filter((line) => line.startsWith('data:'))
    .map((line) => line.slice(5).trim())
    .filter(Boolean);
  if (data.length === 0) throw new Error(`MCP event stream has no data lines: ${text.slice(0, 200)}`);
  return JSON.parse(data[data.length - 1]) as JsonRpcResponse;
}

export class McpClient {
  private sessionId: string | undefined;
  private nextId = 1;

  constructor(
    private readonly request: APIRequestContext,
    private readonly url: string,
    private readonly apiKey: string
  ) {}

  private async rpc(method: string, params?: unknown): Promise<unknown> {
    const isNotification = method.startsWith('notifications/');
    const response = await this.request.post(this.url, {
      headers: {
        Accept: 'application/json, text/event-stream',
        'Content-Type': 'application/json',
        Authorization: `Bearer ${this.apiKey}`,
        ...(this.sessionId ? { 'Mcp-Session-Id': this.sessionId } : {})
      },
      data: isNotification
        ? { jsonrpc: '2.0', method, params }
        : { jsonrpc: '2.0', id: this.nextId++, method, params },
      failOnStatusCode: false
    });

    const sid = response.headers()['mcp-session-id'];
    if (sid) this.sessionId = sid;

    const text = await response.text();
    if (!response.ok()) throw new Error(`MCP ${method} returned ${response.status()}: ${text.slice(0, 300)}`);
    if (isNotification) return undefined;

    const contentType = response.headers()['content-type'] ?? '';
    const payload = contentType.includes('text/event-stream')
      ? parseEventStream(text)
      : (JSON.parse(text) as JsonRpcResponse);
    if (payload.error) throw new Error(`MCP ${method} error: ${JSON.stringify(payload.error)}`);
    return payload.result;
  }

  async initialize(): Promise<void> {
    await this.rpc('initialize', {
      protocolVersion: '2025-06-18',
      capabilities: {},
      clientInfo: { name: 'harborrag-automation-testing', version: '1.0.0' }
    });
    await this.rpc('notifications/initialized', {});
  }

  /** Calls an MCP tool and returns its structured result when the server sends one, else the parsed text. */
  async callTool(name: string, args: Record<string, unknown>): Promise<Record<string, unknown>> {
    const result = (await this.rpc('tools/call', { name, arguments: args })) as {
      structuredContent?: Record<string, unknown>;
      content?: Array<{ type: string; text?: string }>;
      isError?: boolean;
    };
    if (result.isError) throw new Error(`MCP tool ${name} reported an error: ${JSON.stringify(result.content)}`);
    if (result.structuredContent) return result.structuredContent;
    const text = result.content?.find((item) => item.type === 'text')?.text ?? '{}';
    return JSON.parse(text) as Record<string, unknown>;
  }
}
