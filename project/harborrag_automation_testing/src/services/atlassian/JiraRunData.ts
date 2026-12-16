import { sleep } from '../../utils/sleep';
import type { JiraService } from './JiraService';
import type { JiraAttachment } from './JiraAttachments';

/** Issue fields that ingestion checks compare with the stored data (summary, type, dates, status, priority, people, labels, comments, attachments). */
export const INGESTION_CHECK_FIELDS = [
  'summary',
  'issuetype',
  'created',
  'updated',
  'status',
  'priority',
  'assignee',
  'reporter',
  'creator',
  'project',
  'labels',
  'comment',
  'attachment'
];

/** The shape of those fields as Jira returns them. */
export type JiraIssueFields = {
  summary: string;
  issuetype: { name: string };
  /** ISO 8601 with an offset without colon, e.g. 2026-11-03T15:51:07.195+0700. */
  created: string;
  updated: string;
  status: { name: string };
  priority: { name: string } | null;
  assignee: { displayName: string } | null;
  reporter: { displayName: string } | null;
  creator: { displayName: string } | null;
  project: { name: string };
  labels: string[];
  comment: { total: number; comments: Array<{ created: string; updated: string }> };
  attachment: Array<{ id: string; filename: string }>;
};

/**
 * What Jira held for a set of issues at one moment. A test takes it before it starts an ingestion, and later
 * checks compare against it, so a change in Jira during the run cannot make the checks fail.
 */
export type JiraSnapshot = {
  issueKeys: string[];
  /** Ingestion check fields per issue key. */
  issues: Record<string, JiraIssueFields>;
  /** Every attachment of every issue in the snapshot (supported and unsupported). */
  attachments: JiraAttachment[];
};

/** Reads the ingestion check fields of one issue from Jira. */
export async function readIssueFields(jira: JiraService, key: string): Promise<{ fields: JiraIssueFields }> {
  const issue = await jira.getIssue(key, INGESTION_CHECK_FIELDS);
  return { fields: issue.fields as unknown as JiraIssueFields };
}

/** Epoch milliseconds of a Jira timestamp. Jira writes the offset without a colon (+0700), which Date.parse may reject. */
export function jiraTimeMs(value: string): number {
  return Date.parse(value.replace(/([+-]\d{2})(\d{2})$/, '$1:$2'));
}

/** Keys of every issue in the project that carries the label, sorted. Read-only JQL search. */
export async function searchKeysByLabel(jira: JiraService, project: string, label: string): Promise<string[]> {
  const issues = await jira.searchAllIssues(`project = ${project} AND labels = "${label}" ORDER BY key ASC`, { fields: ['key'] });
  return issues.map((issue) => issue.key).sort();
}

/**
 * Waits until a JQL search returns the issue. Jira's search index can lag a freshly created issue, and an ingestion
 * that discovers issues through search would then miss it. Throws when the issue is not searchable within the timeout.
 */
export async function waitUntilSearchable(jira: JiraService, key: string, timeoutMs = 60_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const found = await jira.searchAllIssues(`key = ${key}`, { fields: ['key'] });
    if (found.some((issue) => issue.key === key)) return;
    if (Date.now() >= deadline) throw new Error(`${key} is not returned by JQL search after ${timeoutMs} ms`);
    await sleep(2000);
  }
}

/** How a tag is written in a summary: "(Story)" by default. */
export type TagMark = (tag: string) => string;
const parenthesisedTag: TagMark = (tag) => `(${tag})`;

/**
 * Tag -> key of the one issue whose summary holds each tag. Pure: the summaries are given. Throws unless every tag
 * is on exactly one of the keys.
 */
export function issuesByTags(
  summaries: Record<string, string>,
  keys: string[],
  tags: string[],
  mark: TagMark = parenthesisedTag
): Record<string, string> {
  const found: Record<string, string> = {};
  for (const tag of tags) {
    const matches = keys.filter((key) => summaries[key].includes(mark(tag)));
    if (matches.length !== 1) {
      throw new Error(`expected one issue tagged ${mark(tag)}, found ${matches.length} (${matches.join(', ')})`);
    }
    found[tag] = matches[0];
  }
  return found;
}

/** issuesByTags on the summaries read from Jira. Read-only. */
export async function findIssuesByTags(
  jira: JiraService,
  keys: string[],
  tags: string[],
  mark?: TagMark
): Promise<Record<string, string>> {
  const summaries: Record<string, string> = {};
  for (const key of keys) summaries[key] = String((await jira.getIssue(key, ['summary'])).fields.summary);
  return issuesByTags(summaries, keys, tags, mark);
}

/** Snapshot of every issue of the project with the label: keys, check fields and attachments. Read-only. */
export async function snapshotIssuesByLabel(jira: JiraService, project: string, label: string): Promise<JiraSnapshot> {
  const issueKeys = await searchKeysByLabel(jira, project, label);
  const issues: Record<string, JiraIssueFields> = {};
  for (const key of issueKeys) issues[key] = (await readIssueFields(jira, key)).fields;
  const attachments: JiraAttachment[] = issueKeys.flatMap((key) =>
    issues[key].attachment.map((attachment) => ({ key, id: attachment.id, filename: attachment.filename }))
  );
  return { issueKeys, issues, attachments };
}
