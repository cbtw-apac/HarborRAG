import type { PostgresService } from './PostgresService';

/**
 * Reads of the chat tables in the control database (migrations 0047 and earlier, see
 * `conversation_sessions` and `conversation_messages` in harborrag-adapters). Read-only: the API writes them.
 */

export type StoredMessage = {
  message_id: string;
  role: 'user' | 'assistant';
  content: string;
  mode: string | null;
  trace_id: string | null;
  citations_json: string | null;
  /** Per-session order; bigint, so the driver returns it as a string. */
  seq: string;
};

/** Messages of a session in stored order (oldest first), as the repository wrote them. */
export function storedMessages(pg: PostgresService, sessionId: string): Promise<StoredMessage[]> {
  return pg.query<StoredMessage>(
    `SELECT message_id, role, content, mode, trace_id, citations_json, seq
       FROM conversation_messages
      WHERE session_id = $1
      ORDER BY seq`,
    [sessionId]
  );
}

/** The project a session row is scoped to, or undefined when the row does not exist. */
export async function storedSessionProject(pg: PostgresService, sessionId: string): Promise<string | null | undefined> {
  const row = await pg.queryOne<{ project_id: string | null }>(
    'SELECT project_id FROM conversation_sessions WHERE session_id = $1',
    [sessionId]
  );
  return row?.project_id;
}
