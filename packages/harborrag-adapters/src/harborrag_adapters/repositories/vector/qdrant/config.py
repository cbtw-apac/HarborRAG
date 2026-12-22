from __future__ import annotations

from enum import StrEnum
from ipaddress import ip_address
from typing import Literal
from urllib.parse import SplitResult, urlsplit

from pydantic import Field, SecretStr, model_validator

from harborrag_adapters.repositories.plugin import RepositoryConfig


class QdrantDeployment(StrEnum):
    """Describes whether the real Qdrant engine is embedded or remote."""

    EMBEDDED = "embedded"
    REMOTE = "remote"


class QdrantVectorConfig(RepositoryConfig):
    """Configures one Qdrant backend without an ambiguous local mode."""

    backend: Literal["qdrant"] = "qdrant"
    deployment: QdrantDeployment = QdrantDeployment.REMOTE
    url: str | None = None
    path: str | None = None
    api_key: SecretStr | None = None
    prefer_grpc: bool = True
    grpc_port: int | None = Field(default=None, ge=1, le=65_535)
    allow_insecure_remote: bool = False

    @model_validator(mode="after")
    def validate_deployment(self) -> QdrantVectorConfig:
        if self.deployment is QdrantDeployment.REMOTE:
            if not self.url:
                raise ValueError("remote Qdrant requires url")
            if self.path is not None:
                raise ValueError("remote Qdrant does not accept path")
            parsed = _parsed_url(self.url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("remote Qdrant url must be an absolute HTTP(S) URL")
            if (
                parsed.scheme != "https"
                and not _is_loopback(parsed.hostname)
                and not self.allow_insecure_remote
            ):
                raise ValueError(
                    "remote Qdrant requires HTTPS; set allow_insecure_remote only "
                    "for an explicitly trusted development network"
                )
            if (
                self.api_key is not None
                and parsed.scheme != "https"
                and not _is_loopback(parsed.hostname)
            ):
                raise ValueError("Qdrant api_key cannot be sent over plaintext transport")
            return self
        if self.url is not None:
            raise ValueError("embedded Qdrant does not accept url")
        if self.api_key is not None:
            raise ValueError("embedded Qdrant does not accept api_key")
        return self


def _parsed_url(url: str) -> SplitResult:
    """Split ``url``, refusing one with an unusable port without quoting any of it.

    An unencoded ``/``, ``?`` or ``#`` in a password moves the port into the password, and
    the Qdrant client's own error then shows that part.
    """
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError:
        raise ValueError(
            "remote Qdrant url is not a valid URL; percent-encode its credentials"
        ) from None
    return parsed


def _is_loopback(host: str) -> bool:
    normalized = host.rstrip(".").lower()
    if normalized == "localhost":
        return True
    try:
        return ip_address(normalized).is_loopback
    except ValueError:
        return False
