"""Unit tests for the LiteParse image engine."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from harborrag_adapters.parsers.errors import ParseError, ParserUnavailableError
from harborrag_adapters.parsers.image.engines.liteparse.config import LiteParseImageConfig
from harborrag_adapters.parsers.image.engines.liteparse.engine import LiteParseImageEngine

pytestmark = pytest.mark.unit


class _FakeLiteParse:
    """Stands in for ``liteparse.LiteParse``."""

    built: list[dict[str, object]]
    text: str | None

    def __init__(self, **options: object) -> None:
        type(self).built.append(options)

    def parse(self, data: bytes) -> object:
        if data == b"broken":
            raise RuntimeError("cannot decode Alex_Example_CV.png")
        return SimpleNamespace(text=type(self).text)


@pytest.fixture
def fake_liteparse(monkeypatch: pytest.MonkeyPatch) -> type[_FakeLiteParse]:
    fake = type("LiteParse", (_FakeLiteParse,), {"built": [], "text": " extracted text "})
    monkeypatch.setitem(sys.modules, "liteparse", SimpleNamespace(LiteParse=fake))
    return fake


def test_the_ocr_server_and_language_reach_liteparse_once(
    fake_liteparse: type[_FakeLiteParse],
) -> None:
    engine = LiteParseImageEngine(
        LiteParseImageConfig(ocr_language="en", ocr_server_url="http://ocr.example.test/ocr")
    )

    first = engine.read(b"image bytes")
    engine.read(b"image bytes")

    assert first.content == "extracted text"
    assert [(element.type, element.content) for element in first.elements] == [
        ("image", "extracted text")
    ]
    assert fake_liteparse.built == [
        {
            "ocr_enabled": True,
            "quiet": True,
            "ocr_language": "en",
            "ocr_server_url": "http://ocr.example.test/ocr",
        }
    ]


def test_code_fences_around_plain_text_are_dropped(fake_liteparse: type[_FakeLiteParse]) -> None:
    fake_liteparse.text = "```python\nscanned prose\n```"

    assert LiteParseImageEngine().read(b"image bytes").content == "scanned prose"


@pytest.mark.parametrize("text", ["", "  ", None])
def test_no_text_gives_an_empty_reading(
    fake_liteparse: type[_FakeLiteParse], text: str | None
) -> None:
    fake_liteparse.text = text

    reading = LiteParseImageEngine().read(b"image bytes")

    assert (reading.content, reading.elements) == ("", [])


def test_a_failure_names_its_class_only(fake_liteparse: type[_FakeLiteParse]) -> None:
    with pytest.raises(ParseError, match="LiteParse could not read image: RuntimeError") as raised:
        LiteParseImageEngine().read(b"broken")

    assert "Alex_Example" not in str(raised.value)


def test_a_missing_package_is_reported_as_not_set_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "liteparse", None)

    with pytest.raises(ParserUnavailableError, match=r"harborrag-adapters\[image\]"):
        LiteParseImageEngine().read(b"image bytes")


def test_a_blank_ocr_server_url_is_unset() -> None:
    assert LiteParseImageConfig(ocr_server_url="  ").ocr_server_url is None


def test_a_rejected_ocr_server_url_is_not_shown() -> None:
    with pytest.raises(ValueError, match="LiteParse ocr_server_url must be .*got list") as error:
        LiteParseImageConfig(
            ocr_server_url=["https://ocr:synthetic-secret@ocr.example.test"]  # type: ignore[arg-type]  # invalid on purpose
        )

    assert "synthetic-secret" not in str(error.value)
