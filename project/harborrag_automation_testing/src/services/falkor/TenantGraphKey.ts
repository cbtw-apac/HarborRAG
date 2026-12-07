import { createHash } from 'crypto';

/**
 * Mirrors `TenantGraphRegistry.graph_for()` in the HarborRAG backend
 * (harborrag-adapters/repositories/graph/falkordb/tenant_pool.py):
 *
 *   f"{prefix}_{sha256(tenant.encode()).hexdigest()}"
 *
 * Given a tenant id (e.g. `e2e_jira_f01_<run id>`), this computes the same
 * physical FalkorDB graph key the backend reads/writes to, without a round
 * trip. `GraphDataReader.resolveGraphNameForTenant` uses this as a fast path
 * and falls back to scanning graphs' `Tenant` nodes if the computed key
 * doesn't exist (e.g. the prefix was reconfigured).
 */
export function computeTenantGraphKey(tenantId: string, prefix: string): string {
  const hash = createHash('sha256').update(tenantId, 'utf8').digest('hex');

  return `${prefix}_${hash}`;
}
