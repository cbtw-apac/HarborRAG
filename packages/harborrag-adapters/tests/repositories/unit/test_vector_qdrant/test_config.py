from __future__ import annotations

import pytest
from pydantic import ValidationError

from harborrag_adapters.repositories.vector.qdrant.config import (
    QdrantDeployment,
    QdrantVectorConfig,
)


def test_remote_config_requires_url() -> None:
    with pytest.raises(ValidationError, match="requires url"):
        QdrantVectorConfig(deployment=QdrantDeployment.REMOTE)


def test_remote_config_rejects_path() -> None:
    with pytest.raises(ValidationError, match="does not accept path"):
        QdrantVectorConfig(url="http://qdrant.invalid", path="/data")


def test_embedded_config_rejects_url() -> None:
    with pytest.raises(ValidationError, match="does not accept url"):
        QdrantVectorConfig(deployment=QdrantDeployment.EMBEDDED, url="http://qdrant.invalid")


def test_embedded_config_rejects_api_key() -> None:
    with pytest.raises(ValidationError, match="does not accept api_key"):
        QdrantVectorConfig(deployment=QdrantDeployment.EMBEDDED, api_key="secret")


def test_embedded_config_with_no_url_or_api_key_succeeds() -> None:
    config = QdrantVectorConfig(deployment=QdrantDeployment.EMBEDDED)
    assert config.deployment == QdrantDeployment.EMBEDDED
    assert config.url is None


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("https://u:hunter2/x@qdrant.invalid:6333", "not a valid URL"),
        ("https://u:hunter2#x@qdrant.invalid:6333", "not a valid URL"),
        ("https://qdrant.invalid:hunter2", "not a valid URL"),
        ("http://u:hunter2@qdrant.invalid:6333", "requires HTTPS"),
    ],
    ids=["slash_in_password", "hash_in_password", "port_not_a_number", "plaintext_remote"],
)
def test_remote_config_refuses_a_url_without_quoting_it(url: str, problem: str) -> None:
    """A Qdrant URL that is refused never shows a part of itself, which can be a password.

    Kills: an unencoded password left to the Qdrant client, whose error quotes what it took
    for a port, and pydantic's error text repeating the rejected input.
    """
    with pytest.raises(ValidationError, match=problem) as refused:
        QdrantVectorConfig(url=url)

    assert "hunter2" not in str(refused.value)
