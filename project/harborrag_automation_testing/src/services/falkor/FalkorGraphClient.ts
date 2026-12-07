import { FalkorDB } from 'falkordb';
import { config } from '../../config/env';

export type FalkorRow = Record<string, unknown>;
export type FalkorQueryParams = Record<string, string | number | boolean | null>;

/**
 * Thin wrapper around the FalkorDB Redis client, reused across a whole test
 * run instead of opening a new socket per query.
 */
export class FalkorGraphClient {
  private connection: Promise<FalkorDB> | null = null;

  private connect(): Promise<FalkorDB> {
    if (!this.connection) {
      this.connection = FalkorDB.connect({
        socket: { host: config.falkor.host, port: config.falkor.port },
        username: config.falkor.username,
        password: config.falkor.password
      });
    }

    return this.connection;
  }

  async listGraphs(): Promise<string[]> {
    const db = await this.connect();

    return db.list();
  }

  async query<T extends FalkorRow = FalkorRow>(
    graphName: string,
    cypher: string,
    params?: FalkorQueryParams
  ): Promise<T[]> {
    const db = await this.connect();
    const graph = db.selectGraph(graphName);
    const result = await graph.query<T>(cypher, params ? { params } : undefined);

    return result.data ?? [];
  }
}

export const falkorGraphClient = new FalkorGraphClient();
