"""Runtime settings read from HARBORRAG_* variables, with their defaults and bounds."""

from __future__ import annotations

import os

import pytest
from pydantic import SecretStr, ValidationError

from harborrag_runtime.config.settings import RuntimeSettings
from harborrag_runtime.config.temporal import TemporalRuntimeConfig
from harborrag_runtime.errors import RuntimeConfigurationError

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_ambient_harborrag_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Decide these cases from their arguments, never from the ambient environment.

    RuntimeSettings reads the whole HARBORRAG_ prefix, so an exported variable or a
    dotenv file loaded by some other test module can satisfy a key these tests assert
    is missing -- which is exactly how they came to pass alone and fail in the suite.
    """
    for name in [key for key in os.environ if key.startswith("HARBORRAG_")]:
        monkeypatch.delenv(name, raising=False)


def test_default_tenant_is_operator_readable() -> None:
    """The default tenant is the readable ``DEFAULT``."""
    assert RuntimeSettings().tenant_id == "DEFAULT"


def test_corpus_access_defaults_to_source_acl() -> None:
    """Corpus access defaults to per-source ACLs with no shared tenant."""
    settings = RuntimeSettings()

    assert settings.corpus_access_mode == "source_acl"
    assert settings.corpus_shared_tenant_id is None


@pytest.mark.parametrize("shared", ["*", "DEFAULT"])
def test_shared_summary_processing_accepts_the_wildcard_or_the_own_tenant(shared: str) -> None:
    """Shared summary processing accepts ``*`` or the process's own tenant."""
    settings = RuntimeSettings(
        corpus_access_mode="tenant_shared",
        corpus_shared_tenant_id=shared,
        summary_processing_allowed=True,
    )

    assert settings.corpus_shared_tenant_id == shared


def test_shared_summary_processing_still_refuses_another_tenant() -> None:
    """Shared summary processing refuses a shared tenant other than the own one."""
    with pytest.raises(ValidationError, match="shared summary processing tenant"):
        RuntimeSettings(
            corpus_access_mode="tenant_shared",
            corpus_shared_tenant_id="finance",
            summary_processing_allowed=True,
        )


@pytest.mark.parametrize("shared", ["**", " * ", "a*"])
def test_the_shared_tenant_wildcard_is_exactly_one_star(shared: str) -> None:
    """Only a single ``*`` is the shared-tenant wildcard."""
    with pytest.raises(ValidationError, match="HARBORRAG_CORPUS_SHARED_TENANT_ID"):
        RuntimeSettings(corpus_access_mode="tenant_shared", corpus_shared_tenant_id=shared)


def test_tenant_id_reads_harborrag_tenant_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tenant comes from HARBORRAG_TENANT_ID."""
    monkeypatch.setenv("HARBORRAG_TENANT_ID", "acme")

    assert RuntimeSettings().tenant_id == "acme"


def test_the_old_tenant_variable_stops_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """The renamed HARBORRAG_INGESTION_TENANT_ID stops startup with the new name."""
    monkeypatch.setenv("HARBORRAG_INGESTION_TENANT_ID", "acme")

    with pytest.raises(
        ValidationError,
        match="HARBORRAG_INGESTION_TENANT_ID was renamed to HARBORRAG_TENANT_ID",
    ):
        RuntimeSettings()


def test_a_blank_old_tenant_variable_counts_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """A blank HARBORRAG_INGESTION_TENANT_ID is ignored."""
    monkeypatch.setenv("HARBORRAG_INGESTION_TENANT_ID", "")

    assert RuntimeSettings().tenant_id == "DEFAULT"


def test_topology_retrieval_policy_is_versioned_configurable_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The topology retrieval policy reads JSON, keeps defaults and refuses out-of-range hops."""
    monkeypatch.setenv(
        "HARBORRAG_TOPOLOGY_RETRIEVAL_POLICY",
        '{"version":"pilot-3","rrf_constant":20,"max_context_tokens":4000}',
    )
    policy = RuntimeSettings().topology_retrieval_policy
    assert policy.version == "pilot-3"
    assert policy.rrf_constant == 20
    assert policy.max_context_tokens == 4000
    assert policy.seed_chunks == 8
    monkeypatch.setenv("HARBORRAG_TOPOLOGY_RETRIEVAL_POLICY", '{"typed_relation_hops":3}')
    with pytest.raises(ValidationError):
        RuntimeSettings()


@pytest.mark.acl
@pytest.mark.parametrize(
    ("variable", "expected"),
    [
        pytest.param(None, 3, id="default_3"),
        pytest.param("5", 5, id="env_5"),
        pytest.param("0", None, id="0_rejected"),
        pytest.param("11", None, id="11_rejected"),
    ],
)
def test_over_fetch_factor_setting(
    monkeypatch: pytest.MonkeyPatch, variable: str | None, expected: int | None
) -> None:
    """HARBORRAG_RETRIEVAL_OVER_FETCH_FACTOR defaults to 3 and is refused outside 1 to 10."""
    if variable is not None:
        monkeypatch.setenv("HARBORRAG_RETRIEVAL_OVER_FETCH_FACTOR", variable)

    if expected is None:
        with pytest.raises(ValidationError, match="retrieval_over_fetch_factor"):
            RuntimeSettings()
        return
    assert RuntimeSettings().retrieval_over_fetch_factor == expected


def test_control_database_pool_settings_are_bounded() -> None:
    """Control database pool settings are taken as given and refuse a zero pool."""
    settings = RuntimeSettings(
        env="prod",
        control_db_url="postgresql+asyncpg://user:pass@database/control",
        secrets_encryption_key="test-encryption-key",
        control_db_pool_size=12,
        control_db_max_overflow=24,
    )

    assert settings.control_db_pool_size == 12
    assert settings.control_db_max_overflow == 24

    with pytest.raises(ValidationError, match="greater than or equal to 1"):
        RuntimeSettings(control_db_pool_size=0)


def test_temporal_worker_capacity_is_configurable_and_cannot_overcommit_pool() -> None:
    """Worker capacity settings reach the worker and may not exceed the database pool."""
    settings = RuntimeSettings(
        control_db_pool_size=12,
        control_db_max_overflow=12,
        temporal_max_concurrent_activities=4,
        temporal_max_concurrent_workflow_tasks=7,
        temporal_max_concurrent_activity_polls=3,
        temporal_max_concurrent_workflow_polls=3,
        temporal_graceful_shutdown_seconds=45,
    )

    assert settings.temporal_max_concurrent_activities == 4
    assert settings.temporal_graceful_shutdown_seconds == 45
    worker = TemporalRuntimeConfig.from_settings(settings).worker
    assert worker.max_concurrent_activities == 4
    assert worker.max_concurrent_workflow_tasks == 7
    assert worker.max_concurrent_activity_polls == 3
    assert worker.max_concurrent_workflow_polls == 3
    assert worker.graceful_shutdown_seconds == 45

    constrained = RuntimeSettings(
        control_db_pool_size=5,
        control_db_max_overflow=0,
        temporal_max_concurrent_activities=2,
    )
    with pytest.raises(RuntimeConfigurationError, match="exceeds the control database pool"):
        TemporalRuntimeConfig.from_settings(constrained)


def test_redis_url_is_secret_and_accepts_tls_scheme() -> None:
    """Secret settings stay out of the settings repr, and ``rediss`` is accepted."""
    settings = RuntimeSettings(
        control_db_url="postgresql+asyncpg://user:database-secret@database/control",
        secrets_encryption_key="test-encryption-key",
        temporal_api_key="temporal-secret",
        redis_url=SecretStr("rediss://user:private@redis.example.com/0"),
        qdrant_api_key="qdrant-secret",
        falkordb_password="graph-secret",
    )

    rendered = repr(settings)
    assert all(
        secret not in rendered
        for secret in (
            "database-secret",
            "temporal-secret",
            "private",
            "qdrant-secret",
            "graph-secret",
        )
    )
    assert settings.redis_url is not None


def test_redis_url_rejects_non_redis_scheme() -> None:
    """A Redis URL with another scheme is refused."""
    with pytest.raises(ValidationError, match="HARBORRAG_REDIS_URL"):
        RuntimeSettings(redis_url=SecretStr("https://redis.example.com"))


def test_remote_plaintext_redis_requires_development_acknowledgement() -> None:
    """Remote plaintext Redis needs the dev acknowledgement, which prod ignores."""
    remote_url = SecretStr("redis://user:private@redis.internal:6379/0")

    with pytest.raises(ValidationError, match="remote Redis requires an encrypted transport"):
        RuntimeSettings(redis_url=remote_url)

    acknowledged = RuntimeSettings(
        redis_url=remote_url,
        redis_allow_insecure_remote=True,
    )
    assert acknowledged.redis_url == remote_url

    with pytest.raises(ValidationError, match="remote Redis requires an encrypted transport"):
        RuntimeSettings(
            env="prod",
            control_db_url="postgresql+asyncpg://database/control",
            secrets_encryption_key="test-encryption-key",
            redis_url=remote_url,
            redis_allow_insecure_remote=True,
        )


def test_remote_plaintext_object_store_requires_development_acknowledgement() -> None:
    """A remote plaintext object store needs the dev acknowledgement, which prod ignores."""
    endpoint = "http://minio.internal:9000"

    with pytest.raises(ValidationError, match="remote object store requires"):
        RuntimeSettings(
            object_store_endpoint_url=endpoint,
            object_store_access_key_id="local-access-key",
            object_store_secret_access_key="local-secret-key",
        )

    acknowledged = RuntimeSettings(
        object_store_endpoint_url=endpoint,
        object_store_access_key_id="local-access-key",
        object_store_secret_access_key="local-secret-key",
        object_store_allow_insecure_remote=True,
    )
    assert acknowledged.object_store_endpoint_url == endpoint

    with pytest.raises(ValidationError, match="remote object store requires"):
        RuntimeSettings(
            env="prod",
            control_db_url="postgresql+asyncpg://database/control",
            secrets_encryption_key="test-encryption-key",
            object_store_endpoint_url=endpoint,
            object_store_allow_insecure_remote=True,
        )


def test_remote_secure_object_store_is_accepted_in_production() -> None:
    """An HTTPS object store is accepted in prod."""
    settings = RuntimeSettings(
        env="prod",
        control_db_url="postgresql+asyncpg://database/control",
        secrets_encryption_key="test-encryption-key",
        object_store_endpoint_url="https://objects.example.com",
    )

    assert settings.object_store_endpoint_url == "https://objects.example.com"


def test_ingestion_metrics_settings_validate_the_listener_port() -> None:
    """Metrics settings are taken as given and refuse port 0."""
    settings = RuntimeSettings(
        metrics_port=9464,
        metrics_bind_address="127.0.0.1",
        langfuse_enabled=True,
    )

    assert settings.metrics_port == 9464
    assert settings.metrics_bind_address == "127.0.0.1"
    assert settings.langfuse_enabled is True

    with pytest.raises(ValidationError, match="greater than or equal to 1"):
        RuntimeSettings(metrics_port=0)


def test_default_sqlite_control_db_does_not_require_an_encryption_key() -> None:
    """The default SQLite control database needs no encryption key."""
    settings = RuntimeSettings()

    assert settings.secrets_encryption_key is None


@pytest.mark.parametrize("env", ["dev", "prod"])
@pytest.mark.parametrize("key", [None, "   "])
def test_reader_settings_do_not_require_an_encryption_key(env: str, key: str | None) -> None:
    """Reader settings need no encryption key.

    Settings are shared by reader-only processes (the MCP server) that never open the
    secret store, so the key is enforced by CompositionRoot.production -- the one place
    that decrypts -- not here. Requiring it globally handed the key to a container with
    no use for it.
    """
    settings = RuntimeSettings(
        env=env,
        control_db_url="postgresql+asyncpg://user:pass@database/control",
        secrets_encryption_key=key,
    )

    assert settings.control_db_url.get_secret_value().startswith("postgresql")


def test_graph_concurrency_settings_are_positive_and_independent() -> None:
    """Graph connection and repair concurrency are separate and refuse zero."""
    settings = RuntimeSettings(
        falkordb_max_connections=24,
        graph_relation_repair_concurrency=6,
    )

    assert settings.falkordb_max_connections == 24
    assert settings.graph_relation_repair_concurrency == 6

    with pytest.raises(ValidationError, match="greater than or equal to 1"):
        RuntimeSettings(graph_relation_repair_concurrency=0)
