import { execFileSync, spawnSync } from 'node:child_process';
import { request as playwrightRequest } from '@playwright/test';
import { config } from '../../config/env';
import { pollUntil } from '../../utils/poll';

/**
 * Stops and starts stack services for the destructive Local flows (HARBORRAG-1372, HARBORRAG-1374).
 *
 * Per service, in this order:
 *  1. HARBORRAG_CONTROL_<SERVICE>_STOP / _START from .env: shell commands, run as given (cmd.exe on Windows).
 *  2. Otherwise the container with the compose label of the service (`api`, `temporal-worker`, `qdrant`, `temporal`),
 *     driven with plain `docker stop|start`. Found once per process; a stopped container is found by `docker ps -a`.
 *
 * Readiness after a start, by default: the API answers /readyz, Temporal and Qdrant answer ok in /readyz and /healthz,
 * and the worker logs `temporal.worker_started`. A service this process stopped is remembered: ensureAllUp() starts it
 * again (Temporal first, the worker last), so a failed step never leaves the stack down. The command values are never
 * printed; only the service and the action are.
 */

export type Service = 'api' | 'worker' | 'qdrant' | 'temporal';

const COMPOSE_LABEL: Record<Service, string> = { api: 'api', worker: 'temporal-worker', qdrant: 'qdrant', temporal: 'temporal' };
const TIMEOUT_MS = 180_000;
/** Dependencies first: the worker needs Temporal and Qdrant up before it can take work. */
const START_ORDER: Service[] = ['temporal', 'qdrant', 'api', 'worker'];

/** Log line that says a service takes work now, for the services whose container runs before they are ready. */
const READY_LOG_LINE: Partial<Record<Service, string>> = { worker: 'temporal.worker_started' };

type Action = 'STOP' | 'START';

/** Timestamp for `docker logs --since`, a second early so a line written right at the start is not missed. */
function startedAt(): string {
  return new Date(Date.now() - 1_000).toISOString();
}

function envName(service: Service, action: Action): string {
  return `HARBORRAG_CONTROL_${service.toUpperCase()}_${action}`;
}

/** The API's readiness probe (/readyz) through the configured base URL. False on any error. */
export async function apiReady(): Promise<boolean> {
  const context = await playwrightRequest.newContext({ baseURL: config.apiBaseUrl });
  try {
    return (await context.get('/readyz', { timeout: 5_000, failOnStatusCode: false })).status() === 200;
  } catch {
    return false;
  } finally {
    await context.dispose();
  }
}

/** Temporal answers ok in the API's /readyz. False while the API cannot reach it (or the API is down). */
export async function temporalReady(): Promise<boolean> {
  const context = await playwrightRequest.newContext({ baseURL: config.apiBaseUrl });
  try {
    const response = await context.get('/readyz', { timeout: 5_000, failOnStatusCode: false });
    const body = (await response.json().catch(() => ({}))) as { checks?: Record<string, string> };
    return body.checks?.temporal === 'ok';
  } catch {
    return false;
  } finally {
    await context.dispose();
  }
}

/** Qdrant answers /healthz on QDRANT_URL. False on any error. */
export async function qdrantReady(): Promise<boolean> {
  const context = await playwrightRequest.newContext();
  try {
    return (await context.get(`${config.qdrant.url}/healthz`, { timeout: 5_000, failOnStatusCode: false })).status() === 200;
  } catch {
    return false;
  } finally {
    await context.dispose();
  }
}

const READINESS: Partial<Record<Service, () => Promise<boolean>>> = { api: apiReady, temporal: temporalReady, qdrant: qdrantReady };

export class StackControl {
  private readonly down = new Set<Service>();
  private readonly containers = new Map<Service, string>();

  /** True when the service runs. A service controlled by its own commands is not checked: true. */
  isUp(service: Service): boolean {
    if (process.env[envName(service, 'START')]) return true;
    return this.isRunning(service);
  }

  async stop(service: Service): Promise<void> {
    this.run(service, 'STOP');
    this.down.add(service);
  }

  /** Starts a service and waits until it is ready: `ready` when given, else the default readiness of the service. */
  async start(service: Service, ready?: () => Promise<boolean>): Promise<void> {
    const since = startedAt();
    this.run(service, 'START');
    this.down.delete(service);
    await this.waitUp(service, since, ready);
  }

  async restart(service: Service, ready?: () => Promise<boolean>): Promise<void> {
    await this.stop(service);
    await this.start(service, ready);
  }

  /**
   * Starts every service that is down, dependencies first, and returns their names. A service this process stopped counts as
   * down; so does a service that is not running, which covers a worker that did not stop it.
   */
  async ensureAllUp(): Promise<Service[]> {
    const started = START_ORDER.filter((service) => this.down.has(service) || !this.isUp(service));
    const since = new Map<Service, string>();
    for (const service of started) {
      since.set(service, startedAt());
      this.run(service, 'START');
      this.down.delete(service);
    }
    for (const service of started) {
      await this.waitUp(service, since.get(service) ?? startedAt());
    }
    return started;
  }

  /**
   * Waits until the container runs, then until its readiness log line appears (a worker runs its container long before it
   * takes work: about 20 s, seen 2026-12-10), then until the readiness check says so. `since` is when the start was issued.
   */
  private async waitUp(service: Service, since: string, ready?: () => Promise<boolean>): Promise<void> {
    if (!process.env[envName(service, 'START')]) {
      await pollUntil(async () => this.isRunning(service), (up) => up, TIMEOUT_MS, 2_000, `${service} running`);
      const line = READY_LOG_LINE[service];
      if (line) {
        await pollUntil(async () => this.logged(service, since, line), (seen) => seen, TIMEOUT_MS, 2_000, `${service} log "${line}"`);
      }
    }
    const check = ready ?? READINESS[service];
    if (check) {
      await pollUntil(check, (ok) => ok, TIMEOUT_MS, 2_000, `${service} ready`);
    }
  }

  /** True when the container's log, from `since` on, holds `line`. */
  private logged(service: Service, since: string, line: string): boolean {
    const out = spawnSync('docker', ['logs', '--since', since, this.container(service)], { encoding: 'utf8', timeout: 20_000 });
    return `${out.stdout ?? ''}${out.stderr ?? ''}`.includes(line);
  }

  private run(service: Service, action: Action): void {
    const custom = process.env[envName(service, action)];
    if (custom) {
      const result = spawnSync(custom, { shell: true, encoding: 'utf8', timeout: TIMEOUT_MS, stdio: ['ignore', 'pipe', 'pipe'] });
      if (result.status !== 0) {
        throw new Error(`${service} ${action.toLowerCase()} (${envName(service, action)}) exited ${result.status}: ${(result.stderr ?? '').slice(0, 300)}`);
      }
      return;
    }
    execFileSync('docker', [action === 'STOP' ? 'stop' : 'start', this.container(service)], {
      encoding: 'utf8',
      timeout: TIMEOUT_MS,
      stdio: ['ignore', 'pipe', 'pipe']
    });
  }

  private container(service: Service): string {
    const known = this.containers.get(service);
    if (known) return known;
    const found = [this.listContainers(service, false), this.listContainers(service, true)].find((names) => names.length > 0) ?? [];
    if (found.length !== 1) {
      throw new Error(
        `${service}: expected one container with label com.docker.compose.service=${COMPOSE_LABEL[service]}, found ${found.length}; ` +
          `set ${envName(service, 'STOP')} and ${envName(service, 'START')}`
      );
    }
    this.containers.set(service, found[0]);
    return found[0];
  }

  private listContainers(service: Service, includeStopped: boolean): string[] {
    const args = ['ps', ...(includeStopped ? ['-a'] : []), '--filter', `label=com.docker.compose.service=${COMPOSE_LABEL[service]}`, '--format', '{{.Names}}'];
    return execFileSync('docker', args, { encoding: 'utf8', timeout: 30_000 }).split(/\s+/).filter(Boolean);
  }

  private isRunning(service: Service): boolean {
    const out = execFileSync(
      'docker',
      ['inspect', '-f', '{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{end}}', this.container(service)],
      { encoding: 'utf8', timeout: 20_000 }
    ).trim();
    const [running, health = ''] = out.split(' ');
    return running === 'true' && (health === '' || health === 'healthy');
  }
}
