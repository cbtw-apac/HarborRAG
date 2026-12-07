import { Pool, type PoolConfig, type QueryResultRow } from 'pg';
import { config } from '../../config/env';

/**
 * Access to the HarborRAG control database (PostgreSQL) for checking what the API stored.
 *
 * By default the pool opens every connection with `default_transaction_read_only=on`, so the
 * server rejects INSERT/UPDATE/DELETE/DDL even if a test asks for one. Set
 * `POSTGRES_TEST_READ_ONLY=false` only when a test has to write, and never against shared data.
 */

export type PostgresSettings = {
  host: string;
  port: number;
  user?: string;
  password?: string;
  database: string;
  readOnly: boolean;
  poolMax: number;
};

const IDENTIFIER = /^[a-zA-Z_][a-zA-Z0-9_]*$/;

/** Quotes a schema or table name. Only plain identifiers are accepted, so no SQL can be injected. */
export function identifier(name: string): string {
  if (!IDENTIFIER.test(name)) {
    throw new Error(`Refusing to use "${name}" as an SQL identifier.`);
  }
  return `"${name}"`;
}

export class PostgresService {
  private pool?: Pool;

  constructor(private readonly settings: PostgresSettings = config.postgres) {}

  /** The database this service reads from. */
  get database(): string {
    return this.settings.database;
  }

  /** Creates the pool on first use. Fails early with a clear message when credentials are missing. */
  private getPool(): Pool {
    if (this.pool) return this.pool;

    if (!this.settings.user || !this.settings.password) {
      throw new Error('POSTGRES_USER and POSTGRES_PASSWORD must be set to use PostgresService.');
    }

    const poolConfig: PoolConfig = {
      host: this.settings.host,
      port: this.settings.port,
      user: this.settings.user,
      password: this.settings.password,
      database: this.settings.database,
      max: this.settings.poolMax,
      connectionTimeoutMillis: 5_000,
      statement_timeout: 15_000
    };
    if (this.settings.readOnly) {
      poolConfig.options = '-c default_transaction_read_only=on';
    }
    this.pool = new Pool(poolConfig);
    return this.pool;
  }

  /** Runs a parameterised query and returns its rows. Use `$1`, `$2`… for values, never string concatenation. */
  async query<T extends QueryResultRow = QueryResultRow>(text: string, values: unknown[] = []): Promise<T[]> {
    const result = await this.getPool().query<T>(text, values);
    return result.rows;
  }

  /** The first row of a query, or undefined when it returns none. */
  async queryOne<T extends QueryResultRow = QueryResultRow>(text: string, values: unknown[] = []): Promise<T | undefined> {
    const rows = await this.query<T>(text, values);
    return rows[0];
  }

  /** Checks the server answers and returns the connected database name and server version. */
  async ping(): Promise<{ database: string; version: string }> {
    const row = await this.queryOne<{ database: string; version: string }>(
      'SELECT current_database() AS database, version() AS version'
    );
    if (!row) throw new Error('PostgreSQL returned no row for the health query.');
    return row;
  }

  /** Whether a table exists in a schema (default `public`). */
  async tableExists(table: string, schema = 'public'): Promise<boolean> {
    const row = await this.queryOne<{ exists: boolean }>(
      'SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = $1 AND table_name = $2) AS exists',
      [schema, table]
    );
    return row?.exists ?? false;
  }

  /** Row count of a table. The name is validated as a plain identifier before it is used in SQL. */
  async countRows(table: string, schema = 'public'): Promise<number> {
    const row = await this.queryOne<{ count: string }>(
      `SELECT COUNT(*) AS count FROM ${identifier(schema)}.${identifier(table)}`
    );
    return Number(row?.count ?? 0);
  }

  /** Closes all pooled connections. Call from test teardown. */
  async close(): Promise<void> {
    await this.pool?.end();
    this.pool = undefined;
  }
}
