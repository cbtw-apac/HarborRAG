import fs from 'node:fs';
import path from 'node:path';
import { config } from '../../config/env';

/**
 * Local E2E source: files written on the host, read by the API and the worker through a bind mount.
 *
 * `HARBORRAG_E2E_LOCAL_ROOT` (host) is mounted at `HARBORRAG_E2E_LOCAL_ROOT_IN_WORKER` in the API and worker
 * containers. Each run copies the static fixtures (`fixtures/local/`) to `<host root>/<run id>/` and its
 * connections point at the container-side twin of that path.
 */

const FIXTURES_DIR = path.resolve('fixtures', 'local');

/** `fixtures/local/manifest.json`: file name -> the keyword written inside it (fixed by ticket HARBORRAG-1370). */
export type LocalManifest = {
  /** 01_supported_formats: the 15 supported files. */
  formats: Record<string, string>;
  /** 01_supported_formats: files with an extension the connector does not accept. */
  unsupported: Record<string, string>;
  /** 03_nested: relative path -> keyword. */
  nested: Record<string, string>;
  deepSubpath: string;
  /** 11_incremental: keywords of the base files and of the changes (ticket HARBORRAG-1371). */
  incremental: Record<'a1' | 'a1x' | 'a2' | 'a2x' | 'b' | 'c' | 'd', string>;
};

export function loadManifest(): LocalManifest {
  return JSON.parse(fs.readFileSync(path.join(FIXTURES_DIR, 'manifest.json'), 'utf8')) as LocalManifest;
}

/** Extensions of the 15 supported types (the default allowed list lacks doc and epub, so a connection lists them all). */
export const SUPPORTED_EXTENSIONS = ['md', 'markdown', 'txt', 'pdf', 'docx', 'doc', 'odt', 'epub', 'pptx', 'csv', 'xlsx', 'png', 'jpg', 'jpeg', 'html'];

export class LocalSource {
  constructor(
    readonly runId: string,
    private readonly hostRoot: string = config.local.hostRoot,
    private readonly workerRoot: string = config.local.workerRoot
  ) {}

  /** Host folder of this run. */
  get runDir(): string {
    return path.join(this.hostRoot, this.runId);
  }

  /**
   * Copies one fixture folder into the run folder and returns its host path. `fixture` is a folder under
   * `fixtures/local/` (for example `01_supported_formats`, or `11_incremental/base`); the copy is named `target`
   * (default: the last part of `fixture`). Timestamps are kept, so the file times in Qdrant can be compared with
   * the file on disk.
   */
  stage(fixture: string, target: string = path.basename(fixture)): string {
    const destination = path.join(this.runDir, target);
    fs.rmSync(destination, { recursive: true, force: true });
    fs.mkdirSync(path.dirname(destination), { recursive: true });
    fs.cpSync(path.join(FIXTURES_DIR, fixture), destination, { recursive: true, preserveTimestamps: true });
    return destination;
  }

  /**
   * Puts a fixture file into a staged folder, replacing a file of the same name. The copy gets the current time as its
   * modification time, so the connector sees the file as changed.
   */
  putFixtureFile(fixtureFile: string, hostFile: string): void {
    fs.copyFileSync(path.join(FIXTURES_DIR, fixtureFile), hostFile);
  }

  /** Container-side absolute path of a host path under the run folder. */
  workerPath(hostPath: string): string {
    const relative = path.relative(this.hostRoot, path.resolve(hostPath));
    if (relative.startsWith('..')) throw new Error(`${hostPath} is not under the local root ${this.hostRoot}`);
    return path.posix.join(this.workerRoot, ...relative.split(path.sep));
  }

  /** Body of the connection upsert for a `local_file` connection over `hostPath`. */
  connectionBody(name: string, hostPath: string, extra: Record<string, unknown> = {}): unknown {
    return {
      source_type: 'local_file',
      name,
      credentials: {},
      config: { source_path: this.workerPath(hostPath), ...extra }
    };
  }

  /** Deletes the run folder. */
  remove(): void {
    fs.rmSync(this.runDir, { recursive: true, force: true });
  }
}
