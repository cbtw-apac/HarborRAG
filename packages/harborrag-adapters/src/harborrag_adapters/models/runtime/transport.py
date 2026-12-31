from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

from pydantic import SecretStr

from harborrag_core.models.headers import is_sensitive_header
from harborrag_core.security.remote_transport import is_loopback_host

from .security import HeaderValue, reveal_secret

_CONTAINER_HOST_ALIASES = frozenset(
    {
        "gateway.docker.internal",
        "host.containers.internal",
        "host.docker.internal",
        "host.lima.internal",
    }
)


def protect_sensitive_headers(value: Any) -> Any:
    """Wrap credential-like header values so repr never renders plaintext."""

    if not isinstance(value, Mapping):
        return value
    return {
        key: (SecretStr(item) if is_sensitive_header(key) and isinstance(item, str) else item)
        for key, item in value.items()
    }


def validate_base_url(
    url: str | None,
    *,
    allowed_hosts: frozenset[str] | None,
    require_https: bool,
) -> None:
    """Enforce endpoint scheme, local-host, and optional host allowlist policy.

    With ``require_https``, plain HTTP is still accepted for loopback hosts and for the
    names Docker, Podman and Lima give the machine that runs the container, such as
    ``host.docker.internal``, so a worker in a container reaches a model server on the
    developer's machine. These names are matched as written and never resolved. The
    allowlist applies to every host, local ones included.
    """

    if not url:
        return
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("invalid provider base URL")
    if parsed.username or parsed.password:
        raise ValueError("provider base URL must not contain user information")
    if parsed.query or parsed.fragment:
        raise ValueError("provider base URL must not contain query or fragment data")
    hostname = parsed.hostname.lower()
    is_local = is_loopback_host(hostname) or hostname.rstrip(".") in _CONTAINER_HOST_ALIASES
    if require_https and not is_local and parsed.scheme != "https":
        raise ValueError(
            "remote provider base URLs must use HTTPS "
            "(security.require_https_for_remote_endpoints: false allows plain HTTP; "
            "security.allowed_base_url_hosts then limits which hosts the family may call)"
        )
    normalized_hosts = (
        {allowed.lower() for allowed in allowed_hosts} if allowed_hosts is not None else None
    )
    if normalized_hosts is not None and hostname not in normalized_hosts:
        raise ValueError(f"provider base URL host {hostname!r} is not allowed")


def reveal_headers(headers: Mapping[str, HeaderValue]) -> dict[str, str]:
    """Resolve header values down to plaintext at the provider call boundary."""

    return {
        key: value for key, item in headers.items() if (value := reveal_secret(item)) is not None
    }
