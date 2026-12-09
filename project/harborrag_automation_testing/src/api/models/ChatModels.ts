/** Callers that own chat sessions in the HARBORRAG-1435 suites. */
export type ChatCaller = 'reader' | 'other-reader';

export type Citation = {
  n: number;
  chunk_id: string;
  document_id: string;
  title: string;
  snippet: string;
  url: string | null;
  page: number | null;
};

/** What the answer cost (schema `Usage`). */
export type Usage = {
  mode: 'instant' | 'classic' | 'advanced';
  reasoning: 'off' | 'low' | 'high';
  steps: number;
  prompt_tokens: number;
  completion_tokens: number;
  reasoning_tokens: number;
  cost_usd: number | null;
};

export type Completion = {
  completion_id: string;
  session_id: string | null;
  trace_id: string;
  mode: string;
  answer: string;
  citations: Citation[];
  usage: Usage;
};

export type HistoryMessage = {
  message_id: string;
  session_id: string;
  role: 'user' | 'assistant';
  content: string;
  /** Assistant messages only. */
  mode: string | null;
  citations: Citation[];
  trace_id: string | null;
  feedback: 'up' | 'down' | null;
  created_at: string;
};

export type SseFrame = {
  id: string | undefined;
  event: string;
  /** Parsed JSON of the `data:` lines; undefined when they are not valid JSON. */
  data: unknown;
  raw: string;
};

export type OpenStream = {
  response: Response;
  close(): void;
};

export type SessionItem = {
  session_id: string;
  title: string;
  project_id: string | null;
  profile_id: string | null;
  message_count: number;
  created_at: string;
  updated_at: string;
};

export type SessionPage = { items: SessionItem[]; next_cursor: string | null };
