import { requireStored } from '../../e2e/RunContext';
import type { JiraSnapshot } from './JiraRunData';

/** The run issues by role. Found by the tag in each issue summary, so no spec hard-codes an issue number. */
export type JiraRunRoles = { attachments: string; pdfYml: string; comments: string; zephyr: string };

/** State shared by the steps of one Jira E2E run. Kept in a file so it survives a worker restart. */
export type RunState = {
  tenant: string;
  project: string;
  /** The Jira issues of the run, taken before the ingestion started (step 2). */
  snapshot?: JiraSnapshot;
  /** The run issues by role, found at step 2 from the snapshot (by the tag in each summary). */
  roles?: JiraRunRoles;
  ingestionId?: string;
  finalStatus?: string;
  statusSeen: string[];
  graph?: string | null;
};

/** The Jira snapshot of the run. Throws if step 2 has not stored one, so a later step never runs against nothing. */
export function requireSnapshot(state: RunState): JiraSnapshot {
  return requireStored(state.snapshot, 'No run snapshot: step 2 must store one first');
}
