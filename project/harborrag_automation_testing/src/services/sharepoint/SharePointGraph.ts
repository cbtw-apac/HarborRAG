import { Buffer } from 'node:buffer';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join, relative, sep } from 'node:path';

/**
 * Microsoft Graph client for writing test data to a SharePoint document library (HARBORRAG-1358 to 1362 test folders).
 *
 * Auth: a bearer token with Files.ReadWrite or Sites.ReadWrite.All on the site (write access). The token is read from
 * the environment and is never printed. The connector's own token is read-only by design (see permissions.py), so do not
 * use it here. Files up to SMALL_FILE_LIMIT are uploaded with one PUT; larger files are reported and skipped.
 */

const GRAPH = 'https://graph.microsoft.com/v1.0';
export const SMALL_FILE_LIMIT = 4 * 1024 * 1024;

export class SharePointGraphError extends Error {
  constructor(
    message: string,
    readonly status: number
  ) {
    super(message);
    this.name = 'SharePointGraphError';
  }
}

export type GraphSite = { id: string; webUrl: string };
export type GraphDrive = { id: string; name: string };
export type UploadPlan = { local: string; remote: string; bytes: number; skipped?: 'too-large' };

/** Reads the token: SHAREPOINT_GRAPH_TOKEN, or the first line of the file in SHAREPOINT_GRAPH_TOKEN_FILE. */
export function graphTokenFromEnv(env: Record<string, string | undefined> = process.env): string {
  if (env.SHAREPOINT_GRAPH_TOKEN) return env.SHAREPOINT_GRAPH_TOKEN.trim();
  if (env.SHAREPOINT_GRAPH_TOKEN_FILE) return readFileSync(env.SHAREPOINT_GRAPH_TOKEN_FILE, 'utf8').trim();
  return '';
}

async function graph<T>(token: string, method: string, url: string, body?: BodyInit, headers: Record<string, string> = {}): Promise<T> {
  const response = await fetch(url, { method, headers: { Authorization: `Bearer ${token}`, ...headers }, body });
  if (!response.ok) {
    // The error text can echo request data; keep only the status and the Graph error code.
    const text = await response.text();
    const code = /"code"\s*:\s*"([^"]+)"/.exec(text)?.[1] ?? 'unknown';
    throw new SharePointGraphError(`Graph ${method} failed: HTTP ${response.status} (${code})`, response.status);
  }
  return (response.status === 204 ? undefined : await response.json()) as T;
}

/** Site from its URL, e.g. https://tenant.sharepoint.com/sites/Name. */
export async function resolveSite(token: string, siteUrl: string): Promise<GraphSite> {
  const url = new URL(siteUrl);
  return graph<GraphSite>(token, 'GET', `${GRAPH}/sites/${url.hostname}:${url.pathname}`);
}

/** Document library of the site by its name (for example "Documents"). */
export async function resolveDrive(token: string, siteId: string, driveName: string): Promise<GraphDrive> {
  const drives = await graph<{ value: GraphDrive[] }>(token, 'GET', `${GRAPH}/sites/${siteId}/drives`);
  const drive = drives.value.find((candidate) => candidate.name === driveName);
  if (!drive) throw new SharePointGraphError(`library "${driveName}" not found on the site`, 404);
  return drive;
}

/** Creates each folder of a remote path that does not exist yet. A folder that already exists is not an error. */
export async function ensureFolders(token: string, driveId: string, remoteDir: string): Promise<void> {
  const parts = remoteDir.split('/').filter(Boolean);
  let parent = '';
  for (const name of parts) {
    const path = parent ? `${parent}/${name}` : name;
    try {
      await graph(token, 'GET', `${GRAPH}/drives/${driveId}/root:/${encodePath(path)}`);
    } catch (error) {
      if (!(error instanceof SharePointGraphError) || error.status !== 404) throw error;
      const createUrl = parent
        ? `${GRAPH}/drives/${driveId}/root:/${encodePath(parent)}:/children`
        : `${GRAPH}/drives/${driveId}/root/children`;
      await graph(token, 'POST', createUrl, JSON.stringify({ name, folder: {}, '@microsoft.graph.conflictBehavior': 'fail' }), {
        'Content-Type': 'application/json'
      }).catch((createError: unknown) => {
        if (!(createError instanceof SharePointGraphError) || createError.status !== 409) throw createError;
      });
    }
    parent = path;
  }
}

/** Uploads one small file with PUT. Creates or replaces the file at the remote path. */
export async function uploadSmallFile(token: string, driveId: string, remotePath: string, content: Buffer): Promise<void> {
  await graph(token, 'PUT', `${GRAPH}/drives/${driveId}/root:/${encodePath(remotePath)}:/content`, new Uint8Array(content), {
    'Content-Type': 'application/octet-stream'
  });
}

/** Deletes one remote file. Used by the incremental flows to remove a file from the library. */
export async function deleteRemoteFile(token: string, driveId: string, remotePath: string): Promise<void> {
  await graph(token, 'DELETE', `${GRAPH}/drives/${driveId}/root:/${encodePath(remotePath)}`);
}

/**
 * Plans the upload of a local folder to a remote folder: every file, with its remote path. Files above SMALL_FILE_LIMIT
 * are marked skipped so the caller can report them (they need an upload session, not implemented here).
 */
export function planUpload(localDir: string, remoteDir: string): UploadPlan[] {
  const plans: UploadPlan[] = [];
  const walk = (dir: string) => {
    for (const entry of readdirSync(dir)) {
      const full = join(dir, entry);
      if (statSync(full).isDirectory()) {
        walk(full);
        continue;
      }
      const bytes = statSync(full).size;
      const rel = relative(localDir, full).split(sep).join('/');
      plans.push({ local: full, remote: `${remoteDir.replace(/\/+$/, '')}/${rel}`, bytes, ...(bytes > SMALL_FILE_LIMIT ? { skipped: 'too-large' as const } : {}) });
    }
  };
  walk(localDir);
  return plans.sort((a, b) => a.remote.localeCompare(b.remote));
}

/** Encodes each path segment, keeping the slashes that separate folders. */
export function encodePath(path: string): string {
  return path.split('/').map(encodeURIComponent).join('/');
}
