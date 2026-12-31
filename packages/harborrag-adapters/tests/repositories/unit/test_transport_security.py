"""Secure-by-default transport validation for remote adapter backends."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from harborrag_adapters.models.runtime.redis_config import RedisConnectionConfig
from harborrag_adapters.repositories.object_store.s3.config import S3ObjectStoreConfig
from harborrag_core.security import is_loopback_host

pytestmark = [pytest.mark.unit, pytest.mark.whitebox]


@pytest.mark.parametrize("host", ["localhost", "localhost.", "127.0.0.2", "::1"])
def test_loopback_host_recognizes_local_aliases(host: str) -> None:
    assert is_loopback_host(host)


def test_model_runtime_redis_requires_tls_for_remote_hosts() -> None:
    with pytest.raises(ValidationError, match="requires an encrypted transport"):
        RedisConnectionConfig(url="redis://user:secret@redis.example.com/0")

    assert RedisConnectionConfig(url="rediss://user:secret@redis.example.com/0")
    assert RedisConnectionConfig(
        url="redis://redis.internal:6379/0",
        allow_insecure_remote=True,
    )


def test_s3_requires_https_for_remote_custom_endpoints() -> None:
    with pytest.raises(ValidationError, match="requires an encrypted transport"):
        S3ObjectStoreConfig(endpoint_url="http://rustfs.example.com:9000")

    assert S3ObjectStoreConfig(endpoint_url="https://rustfs.example.com:9000")
    assert S3ObjectStoreConfig(
        endpoint_url="http://rustfs:9000",
        allow_insecure_remote=True,
    )
    assert S3ObjectStoreConfig(endpoint_url="http://127.0.0.1:9000")


@pytest.mark.parametrize(
    "endpoint",
    [
        "ftp://rustfs.example.com/bucket",
        "https://user:secret@rustfs.example.com",
        "https://rustfs.example.com?token=secret",
        "https://rustfs.example.com#fragment",
    ],
)
def test_s3_rejects_malformed_or_secret_bearing_endpoints(endpoint: str) -> None:
    with pytest.raises(ValidationError, match="S3"):
        S3ObjectStoreConfig(endpoint_url=endpoint)
