"""Summary projection wiring for the source scopes of one tenant.

The summary model resolves without an accepted extraction build. Shared summary processing
applies only to the tenant the process runs in.
"""

from dataclasses import dataclass

from harborrag_adapters.models.chat import HarborChatClientConfig
from harborrag_adapters.repositories.database import IngestionControlPlaneDatabase
from harborrag_adapters.repositories.object_store import (
    ImmutableArtifactReader,
    ImmutableArtifactWriter,
)
from harborrag_adapters.topology import default_extraction_profile
from harborrag_core.ports.storage import VectorRepositoryPort
from harborrag_core.summaries import SummaryFacet, SummaryLease, SummaryPolicy
from harborrag_core.topology.budget import IndexingBudgetLimits
from harborrag_core.topology.config import TenantIndexingConfig
from harborrag_runtime.config.graph_build import GraphBuildConfig
from harborrag_runtime.config.settings import RuntimeSettings

from .contextual import Embedder
from .description_factory import ConfiguredDescriptionGenerator
from .embedding_profile import build_contextual_profile
from .entity_summary_index import EntitySummaryIndex
from .summary_inputs import SummaryInputLoader
from .summary_policy import build_summary_policy
from .summary_service import SummaryProjectionService


@dataclass(frozen=True)
class SummaryRuntimeFactory:
    """Build the summary policy, generator, entity index and projection service of a tenant.

    Attributes:
        settings: Runtime settings, including the shared summary processing approval.
        control: Control-plane database the summaries and topology repositories live in.
        reader: Reader of the immutable artifacts a summary reads.
        writer: Writer of the artifacts a summary produces.
        vectors: Vector repository that makes accepted cards search entry points. Without
            it, or without ``embed``, cards are read-time only.
        embed: Embedder for the card points, required together with ``vectors``.
    """

    settings: RuntimeSettings
    control: IngestionControlPlaneDatabase
    reader: ImmutableArtifactReader
    writer: ImmutableArtifactWriter
    vectors: VectorRepositoryPort | None = None
    embed: Embedder | None = None

    def policy(
        self, tenant_id: str | None = None, source_scope_id: str | None = None
    ) -> SummaryPolicy:
        """Return the policy one scope runs under, the tenant settings plus its own facets."""
        policy = build_summary_policy(self.settings)
        if self.settings.summary_processing_allowed and tenant_id == self.settings.tenant_id:
            policy = policy.model_copy(
                update={"processing_policy_revision": self.settings.summary_processing_revision}
            )
        facets, concurrency = self._scope_settings(tenant_id, source_scope_id)
        if not facets and concurrency == policy.max_concurrency:
            return policy
        return policy.model_copy(update={"facets": facets, "max_concurrency": concurrency})

    def _scope_settings(
        self, tenant_id: str | None, source_scope_id: str | None
    ) -> tuple[tuple[SummaryFacet, ...], int]:
        """Return the scope's facets and the tenant's card concurrency from graph build."""
        concurrency = int(SummaryPolicy.model_fields["max_concurrency"].default)
        if tenant_id is None:
            return (), concurrency
        config = GraphBuildConfig.from_settings(self.settings)
        for tenant in config.tenants:
            if tenant.tenant_id != tenant_id:
                continue
            concurrency = tenant.budget.max_concurrency
            for source in tenant.sources:
                if source.source_scope_id == source_scope_id:
                    return tuple(facet.as_policy_facet() for facet in source.facets), concurrency
        return (), concurrency

    async def initialize(self, tenant_id: str) -> None:
        """Apply the configured tenant gate and shared durable budget once at startup."""
        config = GraphBuildConfig.from_settings(self.settings)
        if self.settings.summary_processing_allowed and tenant_id == self.settings.tenant_id:
            self.control.summaries.allow_shared_processing(
                tenant_id, self.settings.summary_processing_revision
            )
        tenant = next((value for value in config.tenants if value.tenant_id == tenant_id), None)
        if tenant is None:
            return
        await self.control.topology.configure_indexing(
            TenantIndexingConfig(
                tenant_id=tenant_id,
                enabled=tenant.llm_enabled,
                prohibited=tenant.prohibited,
                spending_paused=tenant.spending_paused,
                budgets=IndexingBudgetLimits(**tenant.budget.model_dump()),
            )
        )

    async def synchronize(self, tenant_id: str) -> None:
        """Configure every known source scope of the tenant, and the tenant card.

        A scope gets a policy when parent summaries are on, the tenant is not prohibited
        and the scope is allowed. With shared summary processing approved for this process's
        tenant, the allowed scopes are those with a published document. Otherwise they are
        the enabled graph-build sources, or every known scope when graph build names none.
        """
        config = GraphBuildConfig.from_settings(self.settings)
        tenant = next((value for value in config.tenants if value.tenant_id == tenant_id), None)
        scopes = set(await self.control.summaries.source_scope_ids(tenant_id))
        if tenant:
            scopes.update(value.source_scope_id for value in tenant.sources)
        enabled = self.settings.topology_parent_enabled and not (tenant and tenant.prohibited)
        if self.settings.summary_processing_allowed and tenant_id == self.settings.tenant_id:
            allowed = set(await self.control.topology.published_source_scope_ids(tenant_id))
        elif tenant:
            allowed = {value.source_scope_id for value in tenant.sources if value.enabled}
        else:
            allowed = scopes
        for scope in sorted(scopes):
            await self.control.summaries.configure(
                tenant_id,
                scope,
                self.policy(tenant_id, scope) if enabled and scope in allowed else None,
            )
        tenant_policy = self.policy(tenant_id) if enabled else None
        await self.control.summaries.configure(
            tenant_id,
            "@tenant",
            tenant_policy if tenant_policy and tenant_policy.tenant_enabled else None,
        )

    def generator(self, lease: SummaryLease) -> ConfiguredDescriptionGenerator:
        """Build the description generator for a leased scope, pinned to the summary model.

        The explicit summary model chooses the rollup pin, independently of extraction
        prompt revisions.

        Args:
            lease: The scope lease, with the policy it was granted under.

        Returns:
            A generator that writes the scope's cards.

        Raises:
            ValueError: The model configuration changed since the lease was granted, so the
                policy must be synchronized before a retry.
        """
        catalog = HarborChatClientConfig.from_file(self.settings.model_config_path)
        if (
            self.policy(lease.tenant_id, lease.source_scope_id).fingerprint
            != lease.policy.fingerprint
        ):
            raise ValueError("summary model configuration changed; synchronize policy before retry")
        profile = default_extraction_profile(catalog, self.settings.topology_parent_model)
        settings = self.settings.model_copy(update={"topology_parent_model": profile.model})
        return ConfiguredDescriptionGenerator(
            settings,
            profile,
            lease.tenant_id,
            "summary:" + lease.source_scope_id,
            frozen_catalog=catalog,
        )

    def entity_index(self) -> EntitySummaryIndex | None:
        """Build the searchable entity index, or None unless it is enabled and wired."""
        if (
            not self.settings.summary_entity_index_enabled
            or self.vectors is None
            or self.embed is None
        ):
            return None
        return EntitySummaryIndex(self.vectors, self.embed, build_contextual_profile(self.settings))

    def service(self) -> SummaryProjectionService:
        """Build the projection service that turns leased scopes into cards."""
        loader = SummaryInputLoader(self.control.summaries, self.reader, self.writer, self.settings)
        return SummaryProjectionService(
            self.control.summaries,
            self.control.topology,
            self.settings,
            self.generator,
            loader.load,
            self.entity_index(),
        )
