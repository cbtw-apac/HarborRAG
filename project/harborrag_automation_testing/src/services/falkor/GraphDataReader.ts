import { config } from '../../config/env';
import { falkorGraphClient, type FalkorGraphClient } from './FalkorGraphClient';
import { graphSearchConfig } from './GraphSearchConfig';
import { computeTenantGraphKey } from './TenantGraphKey';

/** Finds the FalkorDB graph that holds the data of one tenant. */
export class GraphDataReader {
  private tenantGraphMapCache: Map<string, string> | null = null;

  constructor(private readonly client: FalkorGraphClient = falkorGraphClient) {}

  async listTenantGraphs(): Promise<string[]> {
    return this.client.listGraphs();
  }

  /**
   * Builds a { tenantId -> FalkorDB graph key } map by reading each graph's
   * embedded `Tenant` node, so callers can resolve a tenant name
   * (e.g. `e2e_jira_f01_<run id>`) to the real graph FalkorDB stores it under
   * (e.g. `harborrag_tenant_<hash>`) without knowing the backend's hashing
   * scheme.
   */
  async buildTenantGraphMap(): Promise<Map<string, string>> {
    if (this.tenantGraphMapCache) {
      return this.tenantGraphMapCache;
    }

    const graphNames = await this.listTenantGraphs();
    const map = new Map<string, string>();

    for (const graphName of graphNames) {
      const [row] = await this.client.query<{ tenantId: string | null }>(
        graphName,
        graphSearchConfig.tenantIdentity
      );

      if (row?.tenantId) {
        map.set(row.tenantId, graphName);
      }
    }

    this.tenantGraphMapCache = map;

    return map;
  }

  /**
   * Resolves a tenant name (e.g. `e2e_jira_f01_<run id>`) to its physical
   * FalkorDB graph key. Tries, in order:
   *  1. The backend's own hashing scheme (`harborrag_tenant_<sha256(tenant)>`)
   *     — a single round trip, no scanning.
   *  2. Scanning graphs' embedded `Tenant` nodes, in case the prefix/hash
   *     scheme was reconfigured.
   *  3. Treating `tenantId` as a literal graph key, for callers that already
   *     pass a real graph name.
   */
  async resolveGraphNameForTenant(tenantId: string): Promise<string | null> {
    const graphNames = await this.listTenantGraphs();
    const computed = computeTenantGraphKey(tenantId, config.falkor.tenantGraphPrefix);

    if (graphNames.includes(computed)) {
      return computed;
    }

    let mapped = (await this.buildTenantGraphMap()).get(tenantId);

    if (!mapped && this.tenantGraphMapCache) {
      // The cached map can predate this tenant's graph (an earlier spec in the same worker built it), so rebuild once.
      this.tenantGraphMapCache = null;
      mapped = (await this.buildTenantGraphMap()).get(tenantId);
    }

    if (mapped) {
      return mapped;
    }

    return graphNames.includes(tenantId) ? tenantId : null;
  }
}

export const graphDataReader = new GraphDataReader();
