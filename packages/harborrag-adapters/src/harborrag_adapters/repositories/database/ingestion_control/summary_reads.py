"""Summary projection reads: the cards and evidence a caller may see.

Reads never queue summary work and never write, so they run under a read-only role. A
card is shown only through the permission snapshots it depends on.
"""

from typing import Literal

from sqlalchemy import select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from harborrag_core.base import utc_now
from harborrag_core.contracts import HarborConflictError
from harborrag_core.ingestion import GraphNodeRecord
from harborrag_core.security.context import AccessContext
from harborrag_core.summaries import (
    SummaryBinding,
    SummaryPolicy,
    SummarySnapshot,
    SummaryView,
)
from harborrag_core.topology.permissions import ResolvedPermissionSnapshot

from .summary_authority import SummaryAuthority
from .summary_schema import SUMMARY_BINDINGS, SUMMARY_SCOPES
from .topology.configuration import read_indexing_config
from .topology.transactions import read_only_transaction


class SummaryReadOperations(SummaryAuthority):
    """The read half of the summary projection."""

    @staticmethod
    def _binding_readable(
        binding: SummaryBinding,
        acl: dict[tuple[Literal["source", "document"], str], ResolvedPermissionSnapshot],
        access: AccessContext,
    ) -> bool:
        """Whether ``access`` may read every permission snapshot the card depends on.

        A card with no permission dependencies, such as one built under shared summary
        processing, is readable by no caller until the graph filter replaces this check.
        """
        deps = binding.manifest.permission_dependencies
        return bool(deps) and all(
            (value := acl.get((dep.resource_kind, dep.resource_id))) is not None
            and value.revision == dep.revision
            and value.can_read(access, now=utc_now())
            for dep in deps
        )

    async def retained_nodes(
        self, tenant_id: str, source_scope_id: str
    ) -> tuple[GraphNodeRecord, ...]:
        """Return the graph nodes the summaries of one source scope are bound to.

        Args:
            tenant_id: Tenant of the source scope.
            source_scope_id: Source scope whose bindings are read.

        Returns:
            The bound nodes, in no particular order.
        """
        async with self._client.sessions() as session:
            rows = (
                (
                    await session.execute(
                        select(SUMMARY_BINDINGS.c.node).where(
                            SUMMARY_BINDINGS.c.tenant_id == tenant_id,
                            SUMMARY_BINDINGS.c.source_scope_id == source_scope_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
        return tuple(GraphNodeRecord.model_validate(row) for row in rows)

    async def entity_evidence(
        self,
        tenant_id: str,
        node_keys: tuple[str, ...],
        *,
        access: AccessContext,
    ) -> dict[str, tuple[str, ...]]:
        """Resolve source-entity summary hits into the evidence they may serve.

        A vector hit carries a node key and nothing else, so every check ``views``
        makes before showing a card is made here before returning a single chunk:
        the tenant gate, the binding's own permission dependencies, and the active
        document versions the card was written over. A stale or unreadable binding
        yields no chunks rather than an unfiltered set.

        Args:
            tenant_id: Tenant the hits belong to; must be ``access``'s tenant.
            node_keys: Node keys of the hits, at most 1000.
            access: The caller.

        Returns:
            The chunks each servable hit may serve, by node key.
        """
        if str(access.tenant_id) != tenant_id or not node_keys or len(node_keys) > 1000:
            return {}
        async with read_only_transaction(self._client) as session:
            state = await read_indexing_config(session, tenant_id)
            if state.config.prohibited:
                return {}
            rows = (
                (
                    await session.execute(
                        select(
                            SUMMARY_BINDINGS,
                            SUMMARY_SCOPES.c.revision,
                            SUMMARY_SCOPES.c.policy,
                        )
                        .join(
                            SUMMARY_SCOPES,
                            (SUMMARY_SCOPES.c.tenant_id == SUMMARY_BINDINGS.c.tenant_id)
                            & (
                                SUMMARY_SCOPES.c.source_scope_id
                                == SUMMARY_BINDINGS.c.source_scope_id
                            ),
                        )
                        .where(
                            SUMMARY_BINDINGS.c.tenant_id == tenant_id,
                            SUMMARY_BINDINGS.c.node_key.in_(node_keys),
                        )
                    )
                )
                .mappings()
                .all()
            )
            acl = await self._resolved_permissions(session, tenant_id)
            snapshots: dict[str, SummarySnapshot | None] = {}
            result: dict[str, tuple[str, ...]] = {}
            for row in rows:
                scope = row["source_scope_id"]
                if scope not in snapshots:
                    snapshots[scope] = await self._scope_snapshot(session, tenant_id, scope)
                chunks = self._servable_entity_chunks(row, snapshots[scope], acl, access)
                if chunks:
                    result[row["node_key"]] = chunks
            return result

    def _servable_entity_chunks(
        self,
        row: RowMapping,
        snapshot: SummarySnapshot | None,
        acl: dict[tuple[Literal["source", "document"], str], ResolvedPermissionSnapshot],
        access: AccessContext,
    ) -> tuple[str, ...]:
        """Return the entity's chunks, or nothing when any single check fails."""
        policy = row["policy"]
        if policy is None or snapshot is None:
            return ()
        binding = SummaryBinding.model_validate(row["binding"])
        manifest = binding.manifest
        if manifest.kind != "SourceEntity" or not manifest.input_chunk_ids:
            return ()
        if not self._binding_readable(binding, acl, access):
            return ()
        if any(
            snapshot.document_versions.get(key) != value
            for key, value in manifest.input_document_versions.items()
        ):
            return ()
        current = (
            binding.revision == row["revision"]
            and manifest.membership_digest == snapshot.membership_digest
            and manifest.policy_fingerprint == SummaryPolicy.model_validate(policy).fingerprint
        )
        return manifest.input_chunk_ids if current else ()

    async def _scope_snapshot(
        self, session: AsyncSession, tenant_id: str, scope: str
    ) -> SummarySnapshot | None:
        try:
            return await self._snapshot(session, tenant_id, scope)
        except HarborConflictError:
            return None

    async def views(
        self,
        tenant_id: str,
        node_keys: tuple[str, ...],
        *,
        access: AccessContext,
        source_scopes: dict[str, str] | None = None,
    ) -> dict[str, SummaryView]:
        """Return the summary view of each node the caller may read.

        Reads never queue summary work. The worker's reconcile and backfill own that, and
        a reader that wrote could not run under a read-only role. A card whose inputs were
        retired is withheld, so they do not leak through old ancestor descriptions.

        Args:
            tenant_id: Tenant of the nodes; must be ``access``'s tenant.
            node_keys: Nodes to describe, at most 1000.
            access: The caller.
            source_scopes: Source scope of each node without a binding, to show the ones
                whose summaries are queued as pending.

        Returns:
            A view per bound node and per pending one. A card the caller may not read
            gets an empty view.
        """
        if str(access.tenant_id) != tenant_id or len(node_keys) > 1000:
            return {}
        async with read_only_transaction(self._client) as session:
            state = await read_indexing_config(session, tenant_id)
            if state.config.prohibited:
                return {key: SummaryView() for key in node_keys}
            rows = (
                (
                    await session.execute(
                        select(
                            SUMMARY_BINDINGS,
                            SUMMARY_SCOPES.c.revision,
                            SUMMARY_SCOPES.c.execution,
                            SUMMARY_SCOPES.c.policy,
                        )
                        .join(
                            SUMMARY_SCOPES,
                            (SUMMARY_SCOPES.c.tenant_id == SUMMARY_BINDINGS.c.tenant_id)
                            & (
                                SUMMARY_SCOPES.c.source_scope_id
                                == SUMMARY_BINDINGS.c.source_scope_id
                            ),
                        )
                        .where(
                            SUMMARY_BINDINGS.c.tenant_id == tenant_id,
                            SUMMARY_BINDINGS.c.node_key.in_(node_keys),
                        )
                    )
                )
                .mappings()
                .all()
            )
            result = {row["node_key"]: SummaryView() for row in rows}
            snapshots: dict[str, SummarySnapshot | None] = {}
            acl = await self._resolved_permissions(session, tenant_id)
            for row in rows:
                if row["policy"] is None:
                    continue
                binding = SummaryBinding.model_validate(row["binding"])
                if not self._binding_readable(binding, acl, access):
                    continue
                scope = row["source_scope_id"]
                if scope not in snapshots:
                    try:
                        snapshots[scope] = await self._snapshot(session, tenant_id, scope)
                    except HarborConflictError:
                        snapshots[scope] = None
                snapshot = snapshots[scope]
                versions_valid = snapshot is not None and all(
                    snapshot.document_versions.get(key) == value
                    for key, value in binding.manifest.input_document_versions.items()
                )
                current = (
                    versions_valid
                    and snapshot is not None
                    and (
                        binding.manifest.kind in {"Structure", "DocumentVersion"}
                        or (
                            binding.revision == row["revision"]
                            and binding.manifest.membership_digest == snapshot.membership_digest
                        )
                    )
                    and binding.manifest.policy_fingerprint
                    == SummaryPolicy.model_validate(row["policy"]).fingerprint
                )
                result[row["node_key"]] = SummaryView(
                    status="current" if current else "stale",
                    execution=row["execution"],
                    card=binding.card if versions_valid else None,
                    coverage_mode=binding.coverage_mode if versions_valid else None,
                    missing_documents=len(binding.manifest.missing_document_ids)
                    if versions_valid and binding.coverage_mode == "partial"
                    else None,
                    included_chunks=len(binding.manifest.input_chunk_ids)
                    if versions_valid
                    else None,
                    child_count=len(binding.manifest.child_keys) if versions_valid else None,
                    artifact_hash=binding.artifact_hash if versions_valid else None,
                    revision=binding.revision,
                    updated_at=binding.updated_at,
                )
            if source_scopes:
                await self._pending_views(session, tenant_id, source_scopes, result)
            return result

    @staticmethod
    async def _pending_views(
        session: AsyncSession,
        tenant_id: str,
        source_scopes: dict[str, str],
        result: dict[str, SummaryView],
    ) -> None:
        scopes = (
            (
                await session.execute(
                    select(SUMMARY_SCOPES).where(
                        SUMMARY_SCOPES.c.tenant_id == tenant_id,
                        SUMMARY_SCOPES.c.source_scope_id.in_(set(source_scopes.values())),
                        SUMMARY_SCOPES.c.policy.is_not(None),
                    )
                )
            )
            .mappings()
            .all()
        )
        states = {row["source_scope_id"]: row for row in scopes}
        for key, scope in source_scopes.items():
            if key not in result and scope in states:
                row = states[scope]
                result[key] = SummaryView(status="pending", execution=row["execution"])
