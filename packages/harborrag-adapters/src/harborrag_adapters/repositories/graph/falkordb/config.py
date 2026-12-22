from __future__ import annotations

from typing import Literal

from pydantic import Field, SecretStr, model_validator

from harborrag_adapters.repositories.plugin import RepositoryConfig
from harborrag_core.security.remote_transport import is_loopback_host


class FalkorDBGraphConfig(RepositoryConfig):
    """Configures the official async FalkorDB client and selected graph key."""

    backend: Literal["falkordb"] = "falkordb"
    host: str = "localhost"
    port: int = Field(default=6379, ge=1, le=65535)
    username: str | None = None
    password: SecretStr | None = None
    graph_name: str = "harborrag"
    tenant_isolation: bool = False
    max_cached_tenants: int = Field(default=64, ge=1, le=10000)
    read_username: str | None = None
    read_password: SecretStr | None = None
    ssl: bool = False
    max_connections: int = Field(default=32, ge=1, le=1000)
    allow_insecure_remote: bool = False

    @model_validator(mode="after")
    def validate_transport(self) -> FalkorDBGraphConfig:
        loopback = is_loopback_host(self.host)
        if (
            (self.password is not None or self.read_password is not None)
            and not self.ssl
            and not loopback
        ):
            raise ValueError("FalkorDB password cannot be sent over plaintext transport")
        if not self.ssl and not loopback and not self.allow_insecure_remote:
            raise ValueError(
                "remote FalkorDB requires SSL; set allow_insecure_remote only "
                "for an explicitly trusted development network"
            )
        return self
