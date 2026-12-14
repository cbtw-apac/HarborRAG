import type { APIRequestContext } from '@playwright/test';
import { config } from '../../config/env';
import { sourceWorkflowId } from './TemporalWorkflows';

type HistoryEvent = { eventId: string; eventType: string; [key: string]: unknown };

/** Events that open an activity or a child workflow. */
const OPENING = new Set(['EVENT_TYPE_ACTIVITY_TASK_SCHEDULED', 'EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED']);
/** Events that close an activity or a child workflow. Each names its opening event (scheduledEventId or initiatedEventId). */
const CLOSING = /^EVENT_TYPE_(ACTIVITY_TASK_(COMPLETED|FAILED|TIMED_OUT|CANCELED)|CHILD_WORKFLOW_EXECUTION_(COMPLETED|FAILED|CANCELED|TIMED_OUT|TERMINATED))$/;
const MAX_DEPTH = 3;

/** The attributes object of an event (the field whose name ends in EventAttributes), or undefined. */
function attributesOf(event: HistoryEvent): Record<string, unknown> | undefined {
  return Object.entries(event).find(([key]) => key.endsWith('EventAttributes'))?.[1] as Record<string, unknown> | undefined;
}

async function readHistory(request: APIRequestContext, workflowId: string): Promise<HistoryEvent[]> {
  const uiUrl = config.temporal.uiUrl.replace(/\/$/, '');
  const response = await request.get(`${uiUrl}/api/v1/namespaces/${config.temporal.namespace}/workflows/${workflowId}/history`, {
    failOnStatusCode: false
  });
  if (!response.ok()) throw new Error(`Temporal history of ${workflowId} answered HTTP ${response.status()}`);
  const body = (await response.json()) as { history?: { events?: HistoryEvent[] }; nextPageToken?: string; next_page_token?: string };
  if (body.nextPageToken || body.next_page_token) throw new Error(`Temporal history of ${workflowId} is paged: the check would read a partial history`);
  return body.history?.events ?? [];
}

/**
 * Work a run still has in flight, read from Temporal history of the source workflow and of every child it has open:
 * `activities` counts the activities scheduled and not yet closed anywhere in that tree. `openChildren` counts child
 * workflows still open. An open child with no activity in flight is idle work, for example a batch waiting for a
 * resume after a pause, so it is not counted as activity. Throws when a history is paged, so a partial read can never
 * look like an idle run.
 */
export async function pendingWork(request: APIRequestContext, ingestionId: string): Promise<{ activities: number; openChildren: number }> {
  let activities = 0;
  let openChildren = 0;

  async function walk(workflowId: string, depth: number): Promise<void> {
    if (depth > MAX_DEPTH) throw new Error(`workflow tree deeper than ${MAX_DEPTH} levels under ${workflowId}`);
    const events = await readHistory(request, workflowId);
    const opened = new Map<string, HistoryEvent>();
    const closed = new Set<string>();
    for (const event of events) {
      if (OPENING.has(event.eventType)) opened.set(event.eventId, event);
      if (CLOSING.test(event.eventType)) {
        const attributes = attributesOf(event);
        const reference = attributes?.scheduledEventId ?? attributes?.initiatedEventId;
        if (reference !== undefined) closed.add(String(reference));
      }
    }
    const children: string[] = [];
    for (const [eventId, event] of opened) {
      if (closed.has(eventId)) continue;
      if (event.eventType === 'EVENT_TYPE_ACTIVITY_TASK_SCHEDULED') {
        activities++;
      } else {
        openChildren++;
        const childId = attributesOf(event)?.workflowId;
        if (typeof childId === 'string') children.push(childId);
      }
    }
    for (const childId of children) await walk(childId, depth + 1);
  }

  await walk(sourceWorkflowId(ingestionId), 0);
  return { activities, openChildren };
}
