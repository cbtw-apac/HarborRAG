"""`harborrag doctor` fails a model catalog whose chat key is blank, naming the variable."""

from __future__ import annotations

from pathlib import Path

import pytest

from harborrag_app.cli.doctor.environment import models_check

pytestmark = pytest.mark.unit

_SHIPPED_CATALOG = Path(__file__).resolve().parents[3] / "config" / "models" / "models.yaml"


@pytest.fixture(autouse=True)
def _catalog_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARBORRAG_CHAT_MODEL", "demo-chat")
    monkeypatch.setenv("HARBORRAG_CHAT_API_KEY", "demo-chat-key")
    monkeypatch.setenv("HARBORRAG_EMBED_MODEL", "demo-embed")
    monkeypatch.setenv("HARBORRAG_EMBED_API_KEY", "demo-embed-key")
    for optional in (
        "HARBORRAG_URL",
        "HARBORRAG_EMBED_PROVIDER",
        "HARBORRAG_RERANKER_MODEL",
        "HARBORRAG_RERANKER_API_KEY",
    ):
        monkeypatch.delenv(optional, raising=False)


def test_models_check_fails_a_blank_chat_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARBORRAG_CHAT_API_KEY", "")

    check = models_check(_SHIPPED_CATALOG)

    assert check.status == "fail"
    assert check.detail == "HARBORRAG_CHAT_API_KEY is blank"
