import type { APIRequestContext } from '@playwright/test';
import { config } from '../../config/env';

/**
 * Read-only access to the Temporal UI HTTP API, which the local stack exposes on port 8080.
 * The address and namespace come from config.temporal (TEMPORAL_UI_URL and HARBORRAG_TEMPORAL_NAMESPACE, both
 * required in .env), the same values the Temporal gRPC service uses. They are read when a workflow is described,
 * not when this file is loaded, so a missing value fails the test that needs it.
 */

/** The workflow of an ingestion run is harborrag-source:<ingestion_id> (the API's workflow_id field). */
export function sourceWorkflowId(ingestionId: string): string {
  return `harborrag-source:${ingestionId}`;
}

/** Temporal status each API ingestion status maps to. queued and running both mean the workflow is still RUNNING. */
export const TEMPORAL_STATUS_FOR_API: Record<string, string> = {
  queued: 'WORKFLOW_EXECUTION_STATUS_RUNNING',
  running: 'WORKFLOW_EXECUTION_STATUS_RUNNING',
  paused: 'WORKFLOW_EXECUTION_STATUS_RUNNING',
  succeeded: 'WORKFLOW_EXECUTION_STATUS_COMPLETED',
  failed: 'WORKFLOW_EXECUTION_STATUS_FAILED',
  cancelled: 'WORKFLOW_EXECUTION_STATUS_CANCELED'
};

export type TemporalWorkflow = { workflowId: string; runId: string; status: string };

/**
 * Describes a workflow by its ID, or returns null while Temporal does not know it yet.
 * A retry run has its own workflow (harborrag-retry:<id>, the API's workflow_id), not the source workflow.
 */
export async function describeWorkflow(request: APIRequestContext, workflowId: string): Promise<TemporalWorkflow | null> {
  const uiUrl = config.temporal.uiUrl.replace(/\/$/, '');
  const response = await request.get(
    `${uiUrl}/api/v1/namespaces/${config.temporal.namespace}/workflows/${workflowId}`,
    { failOnStatusCode: false }
  );
  if (response.status() === 404) return null;
  if (!response.ok()) throw new Error(`Temporal describe workflow answered HTTP ${response.status()}`);
  const body = (await response.json()) as {
    workflowExecutionInfo: { execution: { workflowId: string; runId: string }; status: string };
  };
  const info = body.workflowExecutionInfo;
  return { workflowId: info.execution.workflowId, runId: info.execution.runId, status: info.status };
}

/** Describes the source workflow of an ingestion run, or returns null while Temporal does not know it yet. */
export function describeSourceWorkflow(request: APIRequestContext, ingestionId: string): Promise<TemporalWorkflow | null> {
  return describeWorkflow(request, sourceWorkflowId(ingestionId));
}
