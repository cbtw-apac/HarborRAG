"""Model telemetry sends Langfuse IDs and counts only, never prompts, answers or keys.

Each family's real client runs over a fake invocation, with the Langfuse sink behind the
dispatcher and the privacy settings of a shipped model catalog. Every request carries
every canary token of the synthetic corpus, the caller's key ID and a raw key, and every
answer or provider error echoes the canary tokens. One more test logs inputs, to show the
default redaction still hides the retrieval query. Each security test names the mutant it
kills.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

import pytest
from chat.chat_client_support import FakeInvocation, response_dict, sync_client
from model_invocation_support import (
    FakeEmbeddingInvocation,
    FakeRerankInvocation,
    embedding_response,
    rerank_response,
)
from model_runtime_support import chat_config, embed_config, rerank_config

from harborrag_adapters.models.chat import HarborChatClientConfig
from harborrag_adapters.models.embed import HarborEmbedClient, HarborEmbedClientConfig
from harborrag_adapters.models.rerank import HarborRerankClientConfig, HarborRerankingClient
from harborrag_adapters.models.runtime.config import ObservabilityConfig
from harborrag_adapters.models.runtime.security import PrivacyConfig
from harborrag_adapters.models.runtime.telemetry import TelemetryDispatcher
from harborrag_adapters.models.runtime.telemetry_adapters import LangfuseTelemetry
from harborrag_core.models.chat import HarborChatMessage, HarborChatMetadata
from harborrag_core.models.embed import HarborEmbedMetadata
from harborrag_core.models.errors import (
    HarborChatProviderError,
    HarborEmbedProviderError,
    HarborModelError,
    HarborRerankProviderError,
)
from harborrag_core.models.rerank import HarborRerankMetadata
from harborrag_core.security.api_keys import generate_key
from harborrag_core.security.canary_corpus import CANARY_CORPUS

pytestmark = [pytest.mark.unit, pytest.mark.acl]

REPOSITORY = Path(__file__).resolve().parents[5]
SHIPPED_CATALOGS = (
    "config/models/models.yaml",
    "config/models/models.production.example.yaml",
)
"""The model catalogs the repository ships, whose privacy settings deployments start from."""
CATALOG_ENVIRONMENT = {
    "HARBORRAG_URL": "https://gateway.example.com/v1",
    "HARBORRAG_CHAT_MODEL": "chat-test",
    "HARBORRAG_CHAT_API_KEY": "synthetic-chat-key",
    "HARBORRAG_EMBED_MODEL": "embed-test",
    "HARBORRAG_EMBED_API_KEY": "synthetic-embed-key",
    "HARBORRAG_RERANKER_MODEL": "rerank-test",
    "HARBORRAG_RERANKER_API_KEY": "synthetic-rerank-key",
    "AZURE_OPENAI_API_KEY": "synthetic-azure-key",
    "AZURE_OPENAI_ENDPOINT": "https://example.openai.azure.com",
    "AZURE_OPENAI_API_VERSION": "2025-01-01-preview",
    "ANTHROPIC_API_KEY": "synthetic-anthropic-key",
    "AWS_REGION": "us-east-1",
    "COHERE_API_KEY": "synthetic-cohere-key",
}
"""Synthetic values for every variable the shipped catalogs read."""
CANARY_TOKENS = tuple(sorted(source.canary for source in CANARY_CORPUS.sources))
"""The canary token of every corpus source."""
CANARY_TEXT = " ".join(CANARY_TOKENS)


class Family(StrEnum):
    """The model family a case calls."""

    CHAT = "chat"
    EMBED = "embed"
    RERANK = "rerank"


class Outcome(StrEnum):
    """How the fake provider answers a case."""

    SUCCESS = "success"
    PROVIDER_ERROR = "provider_error"


FAMILY_CONFIGS: Mapping[Family, Callable[[Path], Any]] = {
    Family.CHAT: HarborChatClientConfig.from_file,
    Family.EMBED: HarborEmbedClientConfig.from_file,
    Family.RERANK: HarborRerankClientConfig.from_file,
}
"""How each family's configuration is read from a shipped catalog."""
PROVIDER_ERRORS: Mapping[Family, type[HarborModelError]] = {
    Family.CHAT: HarborChatProviderError,
    Family.EMBED: HarborEmbedProviderError,
    Family.RERANK: HarborRerankProviderError,
}
"""The family error a provider failure is raised as, which keeps its message."""


@dataclass
class _RecordingObservation:
    """A Langfuse observation that records every update into its client's calls.

    Attributes:
        calls: The client's calls, shared with it.
    """

    calls: list[tuple[str, dict[str, object]]]

    def update(self, **kwargs: object) -> None:
        """Record the update's arguments."""
        self.calls.append(("update", kwargs))

    def end(self) -> None:
        """Record nothing; an observation ends without arguments."""


@dataclass
class RecordingLangfuse:
    """A Langfuse client that records the arguments of every observation call.

    Attributes:
        calls: Each ``start_observation`` and ``update``, as its name and keyword arguments.
    """

    calls: list[tuple[str, dict[str, object]]] = field(default_factory=list)

    def start_observation(self, **kwargs: object) -> _RecordingObservation:
        """Record the observation's arguments and return it."""
        self.calls.append(("start_observation", kwargs))
        return _RecordingObservation(self.calls)

    def metadata(self) -> list[Mapping[str, object]]:
        """Return the metadata of every recorded call that carries any."""
        return [
            metadata
            for _, arguments in self.calls
            if isinstance(metadata := arguments.get("metadata"), Mapping)
        ]


@pytest.fixture
def shipped_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set every variable the shipped catalogs read to a synthetic value."""
    for name, value in CATALOG_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)


def _shipped_observability(family: Family, catalog: str) -> ObservabilityConfig:
    """Return a family's observability settings from a shipped catalog, switched on."""
    config = FAMILY_CONFIGS[family](REPOSITORY / catalog)
    observability = config.observability
    assert isinstance(observability, ObservabilityConfig)
    return observability.model_copy(update={"enabled": True})


def _answers(family: Family, outcome: Outcome) -> list[object]:
    """Return what the fake provider answers: canary text, or an error that echoes it.

    The compact embedding configuration sends its inputs in batches, so an embedding
    succeeds with one answer per batch.
    """
    if outcome is Outcome.PROVIDER_ERROR:
        return [
            PROVIDER_ERRORS[family](f"provider echoed the prompt: {CANARY_TEXT}", retryable=False)
        ]
    if family is Family.CHAT:
        return [response_dict(CANARY_TEXT)]
    if family is Family.EMBED:
        batch = embed_config().default_batch_size
        return [
            embedding_response([[0.1, 0.2, 0.3]] * len(CANARY_TOKENS[start : start + batch]))
            for start in range(0, len(CANARY_TOKENS), batch)
        ]
    return [
        rerank_response(
            [(index, 1.0 - index / 10) for index in range(len(CANARY_TOKENS))],
            documents=dict(enumerate(CANARY_TOKENS)),
        )
    ]


def _call(
    family: Family, telemetry: TelemetryDispatcher, answers: list[object], key: Mapping[str, str]
) -> None:
    """Send one request carrying every canary token and the key, as ``family`` sends it."""
    if family is Family.CHAT:
        client = sync_client(chat_config(), backend=FakeInvocation(answers), telemetry=telemetry)
        client.chat(
            [HarborChatMessage.system(CANARY_TEXT), HarborChatMessage.user(CANARY_TEXT)],
            metadata=HarborChatMetadata(
                retrieval_query=CANARY_TEXT,
                source_citations=tuple(
                    {"title": token, "excerpt": token} for token in CANARY_TOKENS
                ),
                **key,
            ),
        )
    elif family is Family.EMBED:
        embedder = HarborEmbedClient(
            embed_config(), invocation=FakeEmbeddingInvocation(answers), telemetry=telemetry
        )
        embedder.embed(list(CANARY_TOKENS), metadata=HarborEmbedMetadata(**key))
    else:
        reranker = HarborRerankingClient(
            rerank_config(), invocation=FakeRerankInvocation(answers), telemetry=telemetry
        )
        reranker.rerank(
            CANARY_TEXT,
            list(CANARY_TOKENS),
            metadata=HarborRerankMetadata(retrieval_query=CANARY_TEXT, **key),
        )


@pytest.mark.usefixtures("shipped_environment")
@pytest.mark.parametrize("outcome", list(Outcome))
@pytest.mark.parametrize("catalog", SHIPPED_CATALOGS, ids=["models.yaml", "production.example"])
@pytest.mark.parametrize("family", list(Family))
def test_model_telemetry_sends_no_canary_or_key_to_langfuse(
    family: Family, catalog: str, outcome: Outcome
) -> None:
    """A model call sends Langfuse the caller's key ID, and no prompt, answer or key.

    A provider error whose message echoes the prompt is a common leak path, so the error
    case raises the family's own error, which keeps its message through the client.

    Kills: ``log_inputs`` or ``log_outputs`` set to true in a shipped catalog, which sends
    the prompt or the answer; the error's message kept when outputs are not logged, which
    sends the echoed prompt as the observation's status message and in its events;
    ``key_id`` missing from the metadata allow-list, so Langfuse cannot tell which key
    made the call.
    """
    new_key = generate_key("dev")
    secret = new_key.raw_key.rpartition(".")[2]
    key = {"key_id": new_key.key_id, "authorization": new_key.raw_key}
    langfuse = RecordingLangfuse()
    telemetry = TelemetryDispatcher(
        [LangfuseTelemetry(langfuse)], config=_shipped_observability(family, catalog)
    )

    if outcome is Outcome.PROVIDER_ERROR:
        with pytest.raises(PROVIDER_ERRORS[family]):
            _call(family, telemetry, _answers(family, outcome), key)
    else:
        _call(family, telemetry, _answers(family, outcome), key)

    recorded = json.dumps(langfuse.calls, default=str)
    assert [name for name, _ in langfuse.calls][:1] == ["start_observation"]
    assert any(name == "update" for name, _ in langfuse.calls)
    assert [token for token in CANARY_TOKENS if token in recorded] == []
    assert new_key.raw_key not in recorded
    assert secret not in recorded
    assert {metadata.get("key_id") for metadata in langfuse.metadata()} == {new_key.key_id}


def test_logged_inputs_still_redact_the_retrieval_query() -> None:
    """With inputs logged, a chat request's retrieval query reaches Langfuse redacted.

    The query retrieval searched for is a rewrite of the question, so it can hold text the
    logged messages do not. Only the default ``redact_fields`` keeps it out of the input.

    Kills: ``retrieval_query`` removed from the default ``redact_fields``, which sends the
    rewritten query in the observation's input.
    """
    langfuse = RecordingLangfuse()
    telemetry = TelemetryDispatcher(
        [LangfuseTelemetry(langfuse)],
        config=ObservabilityConfig(enabled=True, privacy=PrivacyConfig(log_inputs=True)),
    )
    client = sync_client(
        chat_config(), backend=FakeInvocation([response_dict("hello")]), telemetry=telemetry
    )

    client.chat(
        [HarborChatMessage.user("hello")],
        metadata=HarborChatMetadata(retrieval_query=CANARY_TEXT),
    )

    [logged] = [
        arguments["input"] for name, arguments in langfuse.calls if name == "start_observation"
    ]
    assert isinstance(logged, Mapping)
    assert logged["messages"][0]["content"] == "hello"
    metadata = logged["metadata"]
    assert isinstance(metadata, Mapping)
    assert metadata["retrieval_query"] == "[REDACTED]"
    recorded = json.dumps(langfuse.calls, default=str)
    assert [token for token in CANARY_TOKENS if token in recorded] == []
