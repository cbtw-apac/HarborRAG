export type SseEvent = { id?: string; event?: string; data: string };

/**
 * Parses a text/event-stream body into events. An event starts at a blank line or at a new id: field,
 * and its data: lines are joined with newlines (SSE rules).
 */
export function parseSse(text: string): SseEvent[] {
  const events: SseEvent[] = [];
  let current: { id?: string; event?: string; data: string[] } = { data: [] };
  const flush = () => {
    if (current.event !== undefined || current.data.length > 0) {
      events.push({ id: current.id, event: current.event, data: current.data.join('\n') });
    }
    current = { data: [] };
  };
  for (const line of text.split(/\r?\n/)) {
    if (line === '') {
      flush();
      continue;
    }
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    const value = colon === -1 ? '' : line.slice(colon + 1).replace(/^ /, '');
    if (field === 'id') {
      if (current.data.length > 0 || current.event !== undefined) flush();
      current.id = value;
    } else if (field === 'event') {
      current.event = value;
    } else if (field === 'data') {
      current.data.push(value);
    }
  }
  flush();
  return events;
}
