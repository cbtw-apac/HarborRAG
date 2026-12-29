"""API process settings, loaded from HARBORRAG_* environment variables (ST2).

Static process config only (ports, limits, CORS); resource configuration
(projects/sources/providers) is DB-backed and API-mutable per plan §4.3. HarborRAG API
keys are the only credential, so no setting here chooses how callers authenticate.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from harborrag_core.contracts.errors import HarborConfigurationError
from harborrag_core.security import RemoteTransportPolicy
from harborrag_runtime.config.settings import REMOVED_AUTH_VARIABLES, variables_with_a_value

from .capacity_scope import CapacityLimits, CapacityTierLimits

_CAPACITY_REDIS_TRANSPORT = RemoteTransportPolicy(
    service="API capacity Redis",
    allowed_schemes=frozenset({"redis", "rediss"}),
    secure_schemes=frozenset({"rediss"}),
)


class TenantCapacityOverride(BaseModel):
    """One tenant's admission-control limits; unset fields keep the default.

    ``extra="forbid"`` makes a typo in an override key a startup failure whose
    pydantic ``loc`` names the offending tenant, rather than a silently
    ignored limit that leaves that customer on the global default.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    requests_per_minute: int | None = Field(default=None, ge=1, le=10_000)
    max_inflight: int | None = Field(default=None, ge=1, le=100)
    user_requests_per_minute: int | None = Field(default=None, ge=1, le=10_000)
    user_max_inflight: int | None = Field(default=None, ge=1, le=100)
    tenant_requests_per_minute: int | None = Field(default=None, ge=1, le=100_000)
    tenant_max_inflight: int | None = Field(default=None, ge=1, le=1_000)


class ApiSettings(BaseSettings):
    """Environment-driven settings for the Control Plane API process.

    Admission control keys on three tiers. The per-principal pair is the historical
    default, and the per-user pair matches it, so a deployment where one credential
    fronts one person is unchanged while a shared service credential gives every person
    their own share. The tenant aggregate is ten times the per-user share, so a customer
    can run about ten users at their full rate and no single customer can drain a
    deployment sized for several.
    """

    model_config = SettingsConfigDict(
        env_prefix="HARBORRAG_", extra="ignore", hide_input_in_errors=True
    )

    host: str = Field(
        default="127.0.0.1",
        description="Loopback by default; container deployments set 0.0.0.0",
    )
    port: int = 8000
    ops_port: int | None = Field(
        default=9465,
        ge=1,
        le=65_535,
        description="The second socket, where Prometheus /metrics answers to the scrape token",
    )
    metrics_scrape_token: SecretStr | None = None
    env: Literal["dev", "staging", "prod"] = Field(
        default="dev",
        description='staging is held to every prod guard: each check tests env != "dev"',
    )
    cors_origins: list[str] = []
    max_request_body_bytes: int = Field(default=1_048_576, ge=1_024, le=16_777_216)
    api_capacity_redis_url: SecretStr | None = None
    api_capacity_allow_insecure_remote: bool = False
    api_requests_per_minute: int = Field(default=60, ge=1, le=10_000)
    api_max_inflight_per_principal: int = Field(default=4, ge=1, le=100)
    api_requests_per_minute_per_user: int = Field(default=60, ge=1, le=10_000)
    api_max_inflight_per_user: int = Field(default=4, ge=1, le=100)
    api_requests_per_minute_per_tenant: int = Field(default=600, ge=1, le=100_000)
    api_max_inflight_per_tenant: int = Field(default=40, ge=1, le=1_000)
    api_tenant_capacity_overrides: dict[str, TenantCapacityOverride] = Field(
        default={},
        description=(
            "Per-tenant limit overrides as a JSON object, such as "
            '{"acme":{"tenant_requests_per_minute":6000}}'
        ),
    )
    http_rate_default: int = Field(
        default=10, ge=1, le=100_000, description="Requests per second per caller on /v1"
    )
    http_rate_chat: int = Field(
        default=2,
        ge=1,
        le=100_000,
        description="Requests per second per caller on chat completions, on their own",
    )
    api_request_timeout_seconds: float = Field(default=120.0, ge=1.0, le=900.0)
    api_stream_timeout_seconds: float = Field(
        default=600.0,
        ge=1.0,
        le=3600.0,
        description=(
            "Wall-clock budget for one SSE body; a stream past it ends with one in-band "
            "error frame instead of a truncated body"
        ),
    )
    chat_stream_heartbeat_seconds: float = Field(
        default=15.0,
        ge=1.0,
        le=300.0,
        description=(
            "Longest quiet time on a chat stream before a ping keeps idle proxies and load "
            "balancers from closing it"
        ),
    )
    docs_enabled: bool = True

    @model_validator(mode="before")
    @classmethod
    def _default_docs_disabled_in_prod(cls, data: object) -> object:
        """Disable Swagger/OpenAPI docs by default in prod unless requested.

        ``docs_enabled`` defaults to True for local/dev ergonomics, but that
        default must not silently expose the API schema in production. If
        ``env`` resolves to "staging" or "prod" and the operator never set
        ``docs_enabled``/``HARBORRAG_DOCS_ENABLED`` explicitly, this flips
        the effective default to False; an explicit value (either way) is
        always respected.
        """
        if (
            isinstance(data, dict)
            and data.get("env") in ("staging", "prod")
            and "docs_enabled" not in data
        ):
            data = {**data, "docs_enabled": False}
        return data

    @field_validator("metrics_scrape_token")
    @classmethod
    def _blank_scrape_token_is_unset(cls, value: SecretStr | None) -> SecretStr | None:
        """Treat a blank scrape token as unset, so ``/metrics`` refuses every request."""
        if value is None or not value.get_secret_value().strip():
            return None
        return value

    @model_validator(mode="after")
    def _validate_ops_port(self) -> ApiSettings:
        if self.ops_port is not None and self.ops_port == self.port:
            raise ValueError("HARBORRAG_OPS_PORT must differ from HARBORRAG_PORT")
        return self

    @model_validator(mode="after")
    def _validate_capacity_backend(self) -> ApiSettings:
        if self.env != "dev" and self.api_capacity_redis_url is None:
            raise ValueError(
                f"HARBORRAG_API_CAPACITY_REDIS_URL is required when HARBORRAG_ENV={self.env}"
            )
        if self.api_capacity_redis_url is not None:
            try:
                _CAPACITY_REDIS_TRANSPORT.validate(
                    self.api_capacity_redis_url.get_secret_value(),
                    allow_insecure_remote=(
                        self.env == "dev" and self.api_capacity_allow_insecure_remote
                    ),
                )
            except ValueError as exc:
                raise ValueError(f"HARBORRAG_API_CAPACITY_REDIS_URL: {exc}") from exc
        return self

    def default_capacity_limits(self) -> CapacityLimits:
        """The three-tier limits every tenant without an override gets."""
        return CapacityLimits(
            user=CapacityTierLimits(
                self.api_requests_per_minute_per_user,
                self.api_max_inflight_per_user,
            ),
            principal=CapacityTierLimits(
                self.api_requests_per_minute,
                self.api_max_inflight_per_principal,
            ),
            tenant=CapacityTierLimits(
                self.api_requests_per_minute_per_tenant,
                self.api_max_inflight_per_tenant,
            ),
        )

    def tenant_capacity_limits(self) -> dict[str, CapacityLimits]:
        """Resolve each configured tenant override against the defaults."""
        defaults = self.default_capacity_limits()
        return {
            tenant_id: _apply_override(defaults, override)
            for tenant_id, override in self.api_tenant_capacity_overrides.items()
        }

    @model_validator(mode="after")
    def _validate_capacity_limits(self) -> ApiSettings:
        """A tenant aggregate below one member's share is unreachable config."""
        _check_tenant_ceiling(self.default_capacity_limits(), "the defaults")
        for tenant_id, override in self.api_tenant_capacity_overrides.items():
            _check_tenant_ceiling(
                _apply_override(self.default_capacity_limits(), override),
                f"tenant {tenant_id!r}",
            )
        return self


def reject_removed_auth_settings(environ: Mapping[str, str]) -> None:
    """Refuse to start while a variable of a removed sign-in mode is still set.

    The settings model ignores unknown variables, so without this check a deployment
    that still sets one would start and silently drop it. A name matches in any case,
    and a blank value counts as unset. The message names the variable and never its
    value, which can be a signing secret.

    Args:
        environ: The process environment.

    Raises:
        HarborConfigurationError: A variable in ``REMOVED_AUTH_VARIABLES`` has a value.
    """
    names = variables_with_a_value(REMOVED_AUTH_VARIABLES, environ)
    if names:
        raise HarborConfigurationError(
            f"{names[0]} is no longer supported: HarborRAG API keys are the only "
            "credential. Unset it, and issue the first key with "
            "`harborrag auth bootstrap-admin`"
        )


def _apply_override(
    defaults: CapacityLimits,
    override: TenantCapacityOverride,
) -> CapacityLimits:
    return CapacityLimits(
        user=CapacityTierLimits(
            override.user_requests_per_minute or defaults.user.requests_per_minute,
            override.user_max_inflight or defaults.user.max_inflight,
        ),
        principal=CapacityTierLimits(
            override.requests_per_minute or defaults.principal.requests_per_minute,
            override.max_inflight or defaults.principal.max_inflight,
        ),
        tenant=CapacityTierLimits(
            override.tenant_requests_per_minute or defaults.tenant.requests_per_minute,
            override.tenant_max_inflight or defaults.tenant.max_inflight,
        ),
    )


def _check_tenant_ceiling(limits: CapacityLimits, subject: str) -> None:
    member_rate = max(limits.user.requests_per_minute, limits.principal.requests_per_minute)
    if limits.tenant.requests_per_minute < member_rate:
        raise ValueError(
            f"API capacity for {subject}: the per-tenant request rate "
            f"({limits.tenant.requests_per_minute}/min) is below the per-user or "
            f"per-principal rate ({member_rate}/min); raise the per-tenant "
            "requests_per_minute or lower the per-user/per-principal one"
        )
    member_inflight = max(limits.user.max_inflight, limits.principal.max_inflight)
    if limits.tenant.max_inflight < member_inflight:
        raise ValueError(
            f"API capacity for {subject}: the per-tenant concurrency ceiling "
            f"({limits.tenant.max_inflight}) is below the per-user or per-principal "
            f"ceiling ({member_inflight}); raise the per-tenant max_inflight or "
            "lower the per-user/per-principal one"
        )
