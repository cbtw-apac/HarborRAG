import { Buffer } from 'node:buffer';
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

/**
 * Skips of a finished source workflow, by reason code (skipped_by_reason of the workflow result). The API does not
 * return these reasons, so they are read from the completed event of the workflow history. Returns null while the
 * workflow has no completed event.
 */
export async function sourceSkipReasons(
  request: APIRequestContext,
  ingestionId: string
): Promise<Record<string, number> | null> {
  const workflow = await describeSourceWorkflow(request, ingestionId);
  if (!workflow) return null;
  const uiUrl = config.temporal.uiUrl.replace(/\/$/, '');
  const response = await request.get(
    `${uiUrl}/api/v1/namespaces/${config.temporal.namespace}/workflows/${workflow.workflowId}/history?execution.runId=${workflow.runId}`,
    { failOnStatusCode: false }
  );
  if (!response.ok()) throw new Error(`Temporal history answered HTTP ${response.status()}`);
  const body = (await response.json()) as {
    history?: { events?: TemporalHistoryEvent[] };
    events?: TemporalHistoryEvent[];
  };
  const events = body.history?.events ?? body.events ?? [];
  const completed = events.find((event) => event.eventType === 'EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED');
  if (!completed) return null;
  for (const payload of completed.workflowExecutionCompletedEventAttributes?.result?.payloads ?? []) {
    const decoded = JSON.parse(Buffer.from(payload.data, 'base64').toString('utf8')) as Record<string, unknown>;
    if (decoded && typeof decoded === 'object' && 'skipped_by_reason' in decoded) {
      return decoded.skipped_by_reason as Record<string, number>;
    }
  }
  return null;
}

type TemporalHistoryEvent = {
  eventType: string;
  workflowExecutionCompletedEventAttributes?: { result?: { payloads?: { data: string }[] } };
};
