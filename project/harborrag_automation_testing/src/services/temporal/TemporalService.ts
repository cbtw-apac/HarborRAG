import { Client, Connection, type WorkflowExecutionInfo } from '@temporalio/client';
import { config } from '../../config/env';

/**
 * Read-only access to the HarborRAG Temporal namespace over gRPC (the SDK's own protocol).
 *
 * It talks to the frontend on port 7233. The Web UI on port 8080 is a browser page, not
 * an API, so it is only used to build links (see `workflowUiUrl`). Nothing here starts,
 * signals, cancels or terminates a workflow.
 */

export type TemporalSettings = {
  address: string;
  namespace: string;
  apiKey?: string;
  uiUrl: string;
};

/** Escapes a value for a Temporal visibility query string literal. */
function quote(value: string): string {
  return `"${value.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"`;
}

export class TemporalService {
  private connection?: Connection;
  private client?: Client;

  constructor(private readonly settings: TemporalSettings = config.temporal) {}

  /** The namespace this service reads from. */
  get namespace(): string {
    return this.settings.namespace;
  }

  /** Opens the gRPC connection on first use and reuses it afterwards. */
  async connect(): Promise<Client> {
    if (this.client) return this.client;

    this.connection = await Connection.connect({
      address: this.settings.address,
      apiKey: this.settings.apiKey || undefined,
      tls: this.settings.apiKey ? true : false
    });
    this.client = new Client({ connection: this.connection, namespace: this.settings.namespace });
    return this.client;
  }

  /**
   * Checks the namespace is reachable and returns how many workflow executions it holds.
   * Fails when the server is down or the namespace does not exist.
   */
  async ping(): Promise<number> {
    const client = await this.connect();
    const { count } = await client.workflow.count();
    return count;
  }

  /** Workflows matching a visibility query, e.g. `ExecutionStatus = "Running"`. Stops at `limit`. */
  async listWorkflows(query = '', limit = 100): Promise<WorkflowExecutionInfo[]> {
    const client = await this.connect();
    const workflows: WorkflowExecutionInfo[] = [];

    for await (const info of client.workflow.list({ query })) {
      workflows.push(info);
      if (workflows.length >= limit) break;
    }
    return workflows;
  }

  /** Running workflows, optionally of one workflow type. */
  async listRunning(options: { workflowType?: string; limit?: number } = {}): Promise<WorkflowExecutionInfo[]> {
    const type = options.workflowType ? ` AND WorkflowType = ${quote(options.workflowType)}` : '';
    return this.listWorkflows(`ExecutionStatus = "Running"${type}`, options.limit);
  }

  /** Executions with a given workflow ID, newest first. Empty when none exist. */
  async findByWorkflowId(workflowId: string, limit = 10): Promise<WorkflowExecutionInfo[]> {
    return this.listWorkflows(`WorkflowId = ${quote(workflowId)} ORDER BY StartTime DESC`, limit);
  }

  /** Link to the namespace's workflow list in the Web UI. */
  workflowsUiUrl(): string {
    return `${this.settings.uiUrl.replace(/\/$/, '')}/namespaces/${encodeURIComponent(this.settings.namespace)}/workflows`;
  }

  /** Link to one workflow execution in the Web UI. */
  workflowUiUrl(workflowId: string, runId: string): string {
    return `${this.workflowsUiUrl()}/${encodeURIComponent(workflowId)}/${encodeURIComponent(runId)}`;
  }

  /** Closes the gRPC connection. Call from test teardown or a global teardown. */
  async close(): Promise<void> {
    await this.connection?.close();
    this.connection = undefined;
    this.client = undefined;
  }
}
