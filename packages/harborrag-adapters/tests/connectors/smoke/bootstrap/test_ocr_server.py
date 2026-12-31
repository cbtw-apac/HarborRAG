"""Unit tests for host-reachable OCR server resolution in the smoke bootstrap."""

from __future__ import annotations

import pytest

from bootstrap import ocr_server
from harborrag_adapters.parsers import (
    HarborImageParser,
    HarborParserFactory,
    HarborParserRegistry,
    HarborPDFParser,
    LiteParseImageConfig,
    LiteParseImageEngine,
    LiteParsePDFConfig,
    LiteParsePDFEngine,
)

pytestmark = [pytest.mark.unit, pytest.mark.whitebox]

CONTAINER_URL = "http://ppocr-server:8888/ocr"


@pytest.fixture(autouse=True)
def _no_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ocr_server.OCR_SERVER_URL_VARIABLE, raising=False)


def _unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr_server, "_resolvable", lambda hostname: False)


def _resolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr_server, "_resolvable", lambda hostname: True)


def test_unresolvable_container_host_falls_back_to_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unresolvable(monkeypatch)

    assert ocr_server.host_ocr_server_url(CONTAINER_URL) == "http://localhost:8888/ocr"


def test_resolvable_host_is_used_exactly_as_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolvable(monkeypatch)

    assert ocr_server.host_ocr_server_url(CONTAINER_URL) == CONTAINER_URL


def test_loopback_url_needs_no_name_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(hostname: str) -> bool:
        raise AssertionError(f"resolution attempted for {hostname!r}")

    monkeypatch.setattr(ocr_server, "_resolvable", fail)

    assert ocr_server.host_ocr_server_url("http://localhost:8888/ocr") == (
        "http://localhost:8888/ocr"
    )


def test_credentials_and_default_port_survive_the_rewrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unresolvable(monkeypatch)

    assert ocr_server.host_ocr_server_url("https://ocr:secret@ppocr-server/v2/ocr") == (
        "https://ocr:secret@localhost/v2/ocr"
    )


def test_explicit_override_wins_without_touching_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(hostname: str) -> bool:
        raise AssertionError(f"resolution attempted for {hostname!r}")

    monkeypatch.setattr(ocr_server, "_resolvable", fail)
    monkeypatch.setenv(ocr_server.OCR_SERVER_URL_VARIABLE, "http://ocr.internal:9000/ocr")

    assert ocr_server.host_ocr_server_url(CONTAINER_URL) == "http://ocr.internal:9000/ocr"


def test_engines_without_a_configured_ocr_server_are_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _unresolvable(monkeypatch)
    harbor_parser = _registry(url=None)

    ocr_server.apply_host_ocr_server_url(harbor_parser)

    assert _urls(harbor_parser) == [None, None]


def test_apply_rewrites_the_pdf_and_the_image_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    _unresolvable(monkeypatch)
    harbor_parser = _registry(url=CONTAINER_URL)

    ocr_server.apply_host_ocr_server_url(harbor_parser)

    assert _urls(harbor_parser) == ["http://localhost:8888/ocr"] * 2


def _registry(*, url: str | None) -> HarborParserRegistry:
    return HarborParserFactory().create_registry(
        families=[
            HarborPDFParser(LiteParsePDFEngine(LiteParsePDFConfig(ocr_server_url=url))),
            HarborImageParser(LiteParseImageEngine(LiteParseImageConfig(ocr_server_url=url))),
        ]
    )


def _urls(harbor_parser: HarborParserRegistry) -> list[str | None]:
    return [harbor_parser.create(name).engine.options.ocr_server_url for name in ("pdf", "image")]
