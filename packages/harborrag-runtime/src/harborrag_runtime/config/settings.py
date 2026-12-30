"""Runtime process settings from HARBORRAG_* environment variables (ST8).

pydantic-settings is a required dependency of this package, and this module is
imported eagerly, by ``execution`` and by ``sdk.configuration`` among others.
Warnings and refusals name a setting, never its value.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Literal, LiteralString
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from harborrag_core.domain.identity import DEFAULT_TENANT_ID
from harborrag_core.ingestion.limits import MAX_BATCH_SIZE, MAX_DOCUMENT_CONCURRENCY
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.observability.log_events import log_event
from harborrag_core.security import RemoteTransportPolicy
from harborrag_core.storage import (
    DEFAULT_STORAGE_NAMESPACE_PREFIX,
    STORAGE_NAMESPACE_PREFIX_PATTERN,
)
from harborrag_core.summary_cards import SUMMARY_DESCRIPTION_MAX_WORDS
from harborrag_core.topology.retrieval_policy import TopologyRetrievalPolicy

if TYPE_CHECKING:
    from harborrag_runtime.config.parsers import ParserCatalog

logger = logging.getLogger("harborrag.runtime.config")

_REMOVED_ENVIRONMENT: dict[str, LiteralString] = {
    "HARBORRAG_QDRANT_COLLECTION_PREFIX": (
        "HARBORRAG_QDRANT_COLLECTION_PREFIX is no longer read; every store is now namespaced "
        "by HARBORRAG_STORAGE_NAMESPACE_PREFIX, so set that instead and see the CHANGELOG "
        "for the reset and re-ingest the namespace change requires."
    ),
    "HARBORRAG_FALKORDB_TENANT_GRAPH_PREFIX": (
        "HARBORRAG_FALKORDB_TENANT_GRAPH_PREFIX is no longer read; every store is now "
        "namespaced by HARBORRAG_STORAGE_NAMESPACE_PREFIX, so set that instead and see the "
        "CHANGELOG for the reset and re-ingest the namespace change requires."
    ),
}
"""Environment variables an earlier release read and this one does not, with the hint.

With ``extra="ignore"`` a stale one would otherwise vanish without a word, and the
stores it used to separate would silently share one namespace.
"""
_warned_removed_environment: set[str] = set()
"""Removed variables already warned about, since settings are built many times per process."""
_ENVIRONMENT_PREFIX = "HARBORRAG_"
"""Prefix of every variable the settings read, which a field name follows."""
REMOVED_ACCESS_VARIABLES: tuple[str, ...] = (
    "HARBORRAG_CORPUS_ACCESS_MODE",
    "HARBORRAG_CORPUS_SHARED_TENANT_ID",
)
"""Variables of the removed shared-tenant corpus access. A value in either refuses the start."""
REMOVED_AUTH_VARIABLES: tuple[str, ...] = ("HARBORRAG_AUTH_MODE", "HARBORRAG_AUTH_SECRET")
"""Variables of the API's removed JWT and unauthenticated modes. A value stops the API's start."""
MCP_KEY_STORE_VARIABLE = "HARBORRAG_MCP_KEY_STORE"
"""Variable that chose the MCP server's removed key file. Only ``MCP_KEY_STORE`` is accepted."""
MCP_KEY_STORE = "postgres"
"""The one key store left, which a 2.0 deployment may still name."""
MCP_READER_TENANT_VARIABLE = "HARBORRAG_MCP_READER_TENANT_ID"
"""Variable that bound the MCP owner token to a tenant. A value stops the MCP server's start."""

_REDIS_TRANSPORT = RemoteTransportPolicy(
    service="Redis",
    allowed_schemes=frozenset({"redis", "rediss"}),
    secure_schemes=frozenset({"rediss"}),
)
_OBJECT_STORE_TRANSPORT = RemoteTransportPolicy(
    service="object store",
    allowed_schemes=frozenset({"http", "https"}),
    secure_schemes=frozenset({"https"}),
)
QDRANT_DEFAULT_REST_PORT = 6333
"""Port the Qdrant client dials for REST when ``HARBORRAG_QDRANT_URL`` names none."""
QDRANT_DEFAULT_GRPC_PORT = 6334
"""Port the Qdrant client dials for gRPC when ``HARBORRAG_QDRANT_GRPC_PORT`` is unset."""
CONTROL_DB_POOL_RECYCLE_SECONDS = 1800
"""Age in seconds after which a pooled control-database connection is replaced."""


def is_blank_secret(value: SecretStr | None) -> bool:
    """Return whether a secret is unset, empty or whitespace-only.

    A blank string is not None, so it would otherwise slip past an
    `is None` check and reach the encryption key derivation as a fixed,
    publicly-guessable value -- weaker than even the dev-default key.
    """
    return value is None or not value.get_secret_value().strip()


def variables_with_a_value(names: Iterable[str], environ: Mapping[str, str]) -> list[str]:
    """Return the variables that ``environ`` gives a value, whatever case it spells them in.

    The settings read their variables in any case, so a guard that looks one up by its exact
    name misses a lowercase line. A blank value, such as Compose's empty default, counts as
    unset.

    Args:
        names: Variables to look for, in upper case.
        environ: A process environment or the values of an env file.

    Returns:
        The names found, in the order of ``names``.
    """
    present = {name.upper() for name, value in environ.items() if value.strip()}
    return [name for name in names if name in present]


def removed_mcp_variables(environ: Mapping[str, str]) -> list[str]:
    """Return the removed MCP server settings that ``environ`` gives a refused value.

    Args:
        environ: A process environment or the values of an env file.

    Returns:
        ``MCP_KEY_STORE_VARIABLE`` when any spelling of it names another store than
        ``MCP_KEY_STORE``, then ``MCP_READER_TENANT_VARIABLE`` when it has any value.
    """
    other_stores = {
        name: value for name, value in environ.items() if value.strip() != MCP_KEY_STORE
    }
    return [
        *variables_with_a_value((MCP_KEY_STORE_VARIABLE,), other_stores),
        *variables_with_a_value((MCP_READER_TENANT_VARIABLE,), environ),
    ]


def reject_removed_access_variables(environ: Mapping[str, str]) -> None:
    """Refuse to start while a removed shared-tenant access variable has a value.

    A name matches in any case and a blank value counts as unset, as ``variables_with_a_value``
    reads them. The message names every variable that is set by its canonical name, in
    sorted order, and the upgrade guide section to follow. It never holds a value.

    Args:
        environ: The process environment.

    Raises:
        ValueError: A variable in ``REMOVED_ACCESS_VARIABLES`` has a non-blank value.
    """
    names = sorted(variables_with_a_value(REMOVED_ACCESS_VARIABLES, environ))
    if not names:
        return
    verb, pronoun = ("was", "it") if len(names) == 1 else ("were", "them")
    raise ValueError(
        f"{', '.join(names)} {verb} removed in 2.1.0; tenant access now comes only from "
        f"group grants. Unset {pronoun}; see 'Remove the shared-tenant settings' in the "
        "2.1.0 upgrade guide"
    )


def reject_removed_access_values(values: Mapping[object, object]) -> None:
    """Refuse a removed access setting passed by code or set in the environment.

    Each key stands for its variable, ``HARBORRAG_`` plus the key in any case, so a settings
    argument or an SDK ``runtime:`` key is refused like the variable. A key that already has
    the prefix, such as a line of the file ``_env_file`` names, stands for itself. A blank
    or ``None`` value counts as unset and never hides a variable that holds a value. One
    message names every removed setting found in ``values`` or in the process environment.

    A file in the directory ``_secrets_dir`` names is not checked. The settings read only
    the files named for their fields there, so ``values`` never holds a removed one.

    Args:
        values: Settings passed by code, keyed by settings field name or variable name.

    Raises:
        ValueError: A removed access setting has a non-blank value.
    """
    passed = {
        name: text
        for name, text in (
            (_variable_name(key), "" if value is None else str(value))
            for key, value in values.items()
        )
        if name in REMOVED_ACCESS_VARIABLES and text.strip()
    }
    reject_removed_access_variables({**os.environ, **passed})


def _variable_name(key: object) -> str:
    """Return the variable a settings key stands for, whether or not it has the prefix."""
    return _ENVIRONMENT_PREFIX + str(key).upper().removeprefix(_ENVIRONMENT_PREFIX)


class RuntimeSettings(BaseSettings):
    """Environment-driven settings for runtime composition."""

    model_config = SettingsConfigDict(
        env_prefix=_ENVIRONMENT_PREFIX, extra="ignore", hide_input_in_errors=True
    )

    env: Literal["dev", "staging", "prod"] = Field(
        default="dev",
        description='Deployment environment; staging gets every prod guard, which tests env != "dev".',
    )
    tenant_id: str = Field(
        default=DEFAULT_TENANT_ID,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    summary_processing_allowed: bool = False
    summary_processing_revision: str = Field(default="v1", min_length=1, max_length=128)
    control_db_url: SecretStr = SecretStr("sqlite+aiosqlite:///./harborrag_control.db")
    control_db_pool_size: int = Field(
        default=40,
        ge=1,
        le=100,
        description=(
            "Matches the Compose defaults: config/temporal.yaml runs 12 activities on each "
            "of six task queues, and TemporalRuntimeConfig refuses 72 > pool + overflow."
        ),
    )
    control_db_max_overflow: int = Field(default=32, ge=0, le=200)
    access_db_url: SecretStr | None = Field(
        default=None,
        description=(
            "Read-only login for permission lookups. Required outside dev, where the "
            "access composition refuses to open without it; dev falls back to control_db_url."
        ),
    )
    access_lookup_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    access_cache_ttl_seconds: int = Field(default=60, ge=1, le=60)
    secrets_encryption_key: SecretStr | None = None
    secrets_encryption_key_file: Path | None = None
    temporal_target: str = "localhost:7233"
    temporal_namespace: str = "harborrag"
    temporal_identity: str = "harborrag-runtime"
    temporal_worker_identity: str = "harborrag-runtime"
    temporal_api_key: SecretStr | None = None
    temporal_tls: bool = False
    temporal_ui_url: str | None = None
    grafana_url: str | None = None
    temporal_allow_insecure_remote: bool = False
    temporal_health_timeout_seconds: float = Field(default=5.0, gt=0)
    ingestion_submission_timeout_seconds: float = Field(
        default=1800.0,
        gt=0,
        description=(
            "How long a queued run may wait for its workflow start before the outbox fails it "
            "as dependency_unavailable instead of starting it once Temporal is back."
        ),
    )
    temporal_max_concurrent_activities: int = Field(default=2, ge=1, le=1000)
    temporal_max_concurrent_workflow_tasks: int = Field(default=4, ge=1, le=1000)
    temporal_max_concurrent_activity_polls: int = Field(default=2, ge=1, le=100)
    temporal_max_concurrent_workflow_polls: int = Field(default=2, ge=1, le=100)
    temporal_graceful_shutdown_seconds: int = Field(default=30, ge=1, le=3600)
    temporal_ingestion_batch_size: int = Field(default=200, ge=1, le=MAX_BATCH_SIZE)
    temporal_ingestion_document_concurrency: int = Field(
        default=8, ge=1, le=MAX_DOCUMENT_CONCURRENCY
    )
    temporal_config_path: Path = Path("config/temporal.yaml")
    schedule_config_path: Path = Path("config/sources/schedules.yaml")
    schedule_metrics_interval_seconds: float = Field(
        default=30.0,
        ge=0,
        le=3600,
        description=(
            "How often a worker exports schedule pause and overlap gauges by describing "
            "every schedule. 0 disables it; with several replicas keep it on one of them."
        ),
    )
    schedule_task_queue: str = Field(default="harborrag-schedules", min_length=1)
    metrics_port: int | None = Field(default=None, ge=1, le=65_535)
    metrics_bind_address: str = Field(default="0.0.0.0", min_length=1)
    langfuse_enabled: bool = False
    redis_url: SecretStr | None = None
    redis_allow_insecure_remote: bool = False
    redis_socket_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    connector_rate_limit_key_prefix: str = Field(
        default="harborrag-connector-rate",
        pattern=r"^[A-Za-z0-9._-]+$",
    )
    refresh_connector_environment: bool = False
    connector_config_path: Path = Path("config/sources/connectors.yaml")
    settings_seed_path: Path = Path("config/settings.yaml")
    parser_config_path: Path = Path("config/ingestion/parsers.yaml")
    model_config_path: Path = Path("config/models/models.yaml")
    graph_build_config_path: Path = Path("config/graph/build.yaml")
    chunking_config_path: Path = Field(
        default=Path("config/ingestion/chunking.yaml"),
        description=(
            "Optional: without the file, built-in chunking profiles and the structure "
            "refiner apply."
        ),
    )
    object_store_provider: str = Field(default="s3", min_length=1)
    object_store_root: Path = Path(".harborrag/objects")
    vector_provider: str = Field(default="qdrant", min_length=1)
    graph_provider: str = Field(default="falkordb", min_length=1)
    object_store_endpoint_url: str | None = "http://localhost:9000"
    object_store_allow_insecure_remote: bool = False
    object_store_region: str = "us-east-1"
    object_store_access_key_id: SecretStr | None = None
    object_store_secret_access_key: SecretStr | None = None
    object_store_session_token: SecretStr | None = None
    storage_namespace_prefix: str = Field(
        default=DEFAULT_STORAGE_NAMESPACE_PREFIX,
        pattern=STORAGE_NAMESPACE_PREFIX_PATTERN,
        description=(
            "One namespace per tenant in every store: `{prefix}_{tenant_id}` names the "
            "Qdrant collections' stem, the FalkorDB graph and the object-store key prefix."
        ),
    )
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: SecretStr | None = None
    qdrant_prefer_grpc: bool = True
    qdrant_grpc_port: int | None = Field(default=None, ge=1, le=65_535)
    qdrant_allow_insecure_remote: bool = False
    falkordb_host: str = "localhost"
    falkordb_port: int = 6379
    falkordb_username: str | None = None
    falkordb_password: SecretStr | None = None
    falkordb_graph: str = "harborrag"
    falkordb_read_username: str | None = None
    falkordb_read_password: SecretStr | None = None
    falkordb_max_cached_tenants: int = Field(default=64, ge=1, le=10000)
    falkordb_ssl: bool = False
    falkordb_max_connections: int = Field(default=32, ge=1, le=1000)
    falkordb_operation_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description=(
            "Time allowed for one FalkorDB command on an open connection, and the time "
            "limit of each graph label read. A large tenant raises it; FalkorDB's "
            "TIMEOUT_MAX, when set, must be 0 or at least this value in milliseconds."
        ),
    )
    graph_relation_repair_concurrency: int = Field(default=8, ge=1, le=1000)
    retired_version_retention_days: int | None = Field(
        default=30,
        ge=0,
        le=36_500,
        description=(
            "Days a RETIRED document version keeps its object-store artifacts and "
            "projection manifest after its projections were cleaned. Past that, the "
            "source-scope maintenance purges them and marks the version PURGED. Unset "
            '(blank, "none" or "off") keeps retired versions forever; 0 purges as soon '
            "as projection cleanup has completed."
        ),
    )
    retired_version_purge_interval_hours: float = Field(
        default=24.0,
        ge=0,
        le=24 * 30,
        description=(
            "How often each ingestion worker sweeps every scope for expired retired "
            "versions, besides the purge after each source run. 0 disables the sweep."
        ),
    )
    falkordb_allow_insecure_remote: bool = False
    embedding_model: str | None = None
    embedding_dimensions: int | None = None
    dense_encoder_profile: str = "dense-default-v1"
    sparse_encoder_profile: str = "bm25-hashed-v1"
    sparse_k: float = Field(default=1.2, gt=0)
    sparse_b: float = Field(default=0.75, ge=0, le=1)
    sparse_fixed_avg_len: float = Field(default=256.0, gt=0)
    retrieval_dense_weight: float = Field(default=0.7, ge=0, le=1)
    retrieval_over_fetch_factor: int = Field(default=3, ge=1, le=10)
    chat_retrieval_top_k: int = Field(default=5, ge=1, le=50)
    chat_retrieval_graph_search: bool = False
    chat_retrieval_min_relevance: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description=(
            "Lowest RetrievalResult.relevance a chunk may have and still be shown to the "
            "chat model or reported as a citation. Retrieval returns its top-k whatever "
            "the quality, so without a floor an off-topic question is answered beside "
            "five unrelated documents and cites all of them. Zero, the default, keeps "
            "every result, so no existing deployment changes behaviour on upgrade. The "
            "useful range depends on the embedding model: scores are normalized cosines, "
            "(cos + 1) / 2, so unrelated text lands near 0.5 and a floor is worth setting "
            "only after measuring the corpus. Never threshold score instead; on the "
            "hybrid lane it is rank arithmetic and its top hit is near 1.0 however poor "
            "the match."
        ),
    )
    chat_tenant_catalogs_enabled: bool = Field(
        default=False,
        description=(
            "Off by default: a tenant catalog moves chat credentials out of the process "
            "environment and into the control database, and gives every configured "
            "tenant its own client with its own connection pool. Existing deployments "
            "keep the single process-wide client until they opt in."
        ),
    )
    chat_tenant_client_cache_size: int = Field(
        default=32,
        ge=1,
        le=1_024,
        description=(
            "Upper bound on cached per-tenant chat clients; each holds a connection pool, "
            "so the least recently used one is disposed rather than kept."
        ),
    )
    topology_operation_seconds: float = Field(default=120, gt=0, le=3600)
    topology_job_seconds: float = Field(default=3600, gt=0, le=86400)
    topology_lease_seconds: int = Field(default=300, ge=3, le=3600)
    topology_max_chunks: int = Field(default=1000, ge=1, le=10000)
    topology_task_queue: str = Field(default="harborrag-topology", min_length=1)
    topology_poll_seconds: float = Field(default=5, ge=1, le=60)
    topology_embedding_max_input_bytes: int = Field(default=8000, ge=100, le=100000)
    topology_parent_enabled: bool = False
    topology_parent_model: str | None = None
    topology_parent_run_budget_usd: Decimal | None = None
    topology_parent_max_output_tokens: int = Field(default=1024, ge=128, le=4096)
    topology_parent_max_fan_in: int = Field(default=8, ge=2, le=32)
    topology_parent_max_input_bytes: int = Field(default=24000, ge=100, le=30000)
    topology_parent_max_input_tokens: int = Field(default=6000, ge=100, le=30000)
    topology_parent_max_calls: int = Field(default=64, ge=1, le=10000)
    summary_task_queue: str = Field(default="harborrag-summaries", min_length=1)
    summary_debounce_seconds: float = Field(default=5, ge=0, le=300)
    summary_max_wait_seconds: float = Field(default=60, ge=1, le=3600)
    summary_tenant_enabled: bool = False
    summary_entity_card_max_words: int = Field(
        default=60,
        ge=20,
        le=SUMMARY_DESCRIPTION_MAX_WORDS,
        description=(
            "A source entity is the first card that spans documents, so it is the one "
            "worth writing as a dossier rather than a navigation hint. Widening this "
            "regenerates source-entity cards and nothing else, because the budget is part "
            "of the summary policy fingerprint."
        ),
    )
    summary_entity_index_enabled: bool = Field(
        default=False,
        description=(
            "Publishes each accepted source-entity card as its own searchable point, so a "
            "question about a whole issue reaches the issue instead of one chunk of it. "
            "Off by default: it needs a vector backend and one embedding per entity."
        ),
    )
    topology_llm_operation_cost_usd: Decimal | None = Field(
        default=None,
        gt=0,
        description=(
            "Explicit conservative per-operation price bound, required before LLM dispatch."
        ),
    )
    topology_derived_enabled: bool = False
    topology_retrieval_policy: TopologyRetrievalPolicy = Field(
        default_factory=TopologyRetrievalPolicy
    )

    @cached_property
    def parser_catalog(self) -> ParserCatalog:
        """The catalog and processing identity pinned at this runtime's first successful load."""
        from harborrag_runtime.config.parsers import load_parser_catalog

        return load_parser_catalog(self.parser_config_path)

    @field_validator("retired_version_retention_days", mode="before")
    @classmethod
    def _disable_retention(cls, value: object) -> object:
        """Read a blank, "none", "off" or "disabled" retention as keeping versions forever."""
        if isinstance(value, str) and value.strip().lower() in {"", "none", "off", "disabled"}:
            return None
        return value

    @field_validator("qdrant_grpc_port", mode="before")
    @classmethod
    def _blank_grpc_port_is_unset(cls, value: object) -> object:
        """Read a blank value, such as Compose's empty default, as no explicit gRPC port."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _warn_removed_environment(self) -> RuntimeSettings:
        """Warn once per process about each removed variable the environment still sets."""
        for name in variables_with_a_value(_REMOVED_ENVIRONMENT, os.environ):
            if name in _warned_removed_environment:
                continue
            _warned_removed_environment.add(name)
            log_event(
                logger,
                "config.removed_setting_ignored",
                level=logging.WARNING,
                hint=_REMOVED_ENVIRONMENT[name],
            )
        return self

    @model_validator(mode="before")
    @classmethod
    def reject_renamed_tenant_variable(cls, data: object) -> object:
        """Refuse a process that still sets the removed HARBORRAG_INGESTION_TENANT_ID."""
        if variables_with_a_value(("HARBORRAG_INGESTION_TENANT_ID",), os.environ):
            raise ValueError("HARBORRAG_INGESTION_TENANT_ID was renamed to HARBORRAG_TENANT_ID")
        return data

    @model_validator(mode="before")
    @classmethod
    def reject_removed_access_settings(cls, data: object) -> object:
        """Refuse a removed access setting from the environment or from code.

        The environment is read directly, because the settings drop unknown variables
        before validation. Arguments are read from ``data`` before they are dropped too.
        """
        reject_removed_access_values(data if isinstance(data, Mapping) else {})
        return data

    @model_validator(mode="after")
    def _require_explicit_qdrant_grpc_port(self) -> RuntimeSettings:
        """Refuse a moved Qdrant REST port while gRPC would still dial the default port.

        The message names neither the URL nor its port. What parses as a port can be
        a fragment of an unencoded password.
        """
        if (
            self.vector_provider != "qdrant"
            or not self.qdrant_prefer_grpc
            or self.qdrant_grpc_port is not None
        ):
            return self
        try:
            port = urlsplit(self.qdrant_url).port
        except ValueError:
            return self
        if port is not None and port != QDRANT_DEFAULT_REST_PORT:
            raise ValueError(
                f"HARBORRAG_QDRANT_URL names a port other than {QDRANT_DEFAULT_REST_PORT}, "
                f"but gRPC would still dial port {QDRANT_DEFAULT_GRPC_PORT} on that host; set "
                "HARBORRAG_QDRANT_GRPC_PORT to the gRPC port of the same Qdrant, or "
                "HARBORRAG_QDRANT_PREFER_GRPC=false to use REST only"
            )
        return self

    @model_validator(mode="after")
    def validate_secret_urls(self) -> RuntimeSettings:
        """Refuse control-database and remote-transport settings that do not fit.

        The secrets encryption key is required only by the process that opens the
        control-plane secret store: ``CompositionRoot.production`` enforces it for any
        non-SQLite database. Reader-only processes such as the MCP server share these
        settings but never decrypt a stored secret, so they are not asked for the key.
        """
        control_db_url = self.control_db_url.get_secret_value().lower()
        is_sqlite_control_db = control_db_url.startswith("sqlite")
        if self.env != "dev" and is_sqlite_control_db:
            raise ValueError(
                "HARBORRAG_CONTROL_DB_URL must use a production database when "
                "HARBORRAG_ENV is staging or prod; SQLite is development-only"
            )
        development = self.env == "dev"
        if self.redis_url is not None:
            try:
                _REDIS_TRANSPORT.validate(
                    self.redis_url.get_secret_value(),
                    allow_insecure_remote=(development and self.redis_allow_insecure_remote),
                )
            except ValueError as exc:
                raise ValueError(f"HARBORRAG_REDIS_URL: {exc}") from exc
        if self.object_store_endpoint_url is not None:
            try:
                _OBJECT_STORE_TRANSPORT.validate(
                    self.object_store_endpoint_url,
                    allow_insecure_remote=(development and self.object_store_allow_insecure_remote),
                )
            except ValueError as exc:
                raise ValueError(f"HARBORRAG_OBJECT_STORE_ENDPOINT_URL: {exc}") from exc
        return self


_DEFAULT_CONTROL_DB_SECRET = RuntimeSettings.model_fields["control_db_url"].default
if not isinstance(_DEFAULT_CONTROL_DB_SECRET, SecretStr):
    raise HarborInvariantError("control_db_url default must be a SecretStr")
DEFAULT_CONTROL_DB_URL = _DEFAULT_CONTROL_DB_SECRET.get_secret_value()
