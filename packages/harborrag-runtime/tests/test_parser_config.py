from __future__ import annotations

import logging
from pathlib import Path
from textwrap import dedent

import pytest

from harborrag_adapters.parsers import (
    HarborImageParser,
    HarborParserFactory,
    HarborParserRegistry,
    HarborPDFParser,
    HarborSingleEngineFamilyParser,
    OcrServerConfig,
    OcrServerEngine,
    PDFParserConfig,
)
from harborrag_runtime.config import (
    ParserConfigurationError,
    load_parser_catalog,
)
from harborrag_runtime.config.parsers.providers import parser_family, supported_parser_names
from harborrag_runtime.config.parsers.schemas import (
    PageEngineDefinition,
    ParserCatalog,
    ParserDefinition,
)

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
SHIPPED_CATALOG = REPO_ROOT / "config" / "ingestion" / "parsers.yaml"
SHIPPED_READER = OcrServerConfig(url="http://page-reader:8080/read", reader="myna-ocr-1.0.0")


def _write_config(tmp_path: Path, content: str) -> Path:
    config_path = tmp_path / "parsers.yaml"
    config_path.write_text(dedent(content), encoding="utf-8")
    return config_path


def test_repository_config_builds_enabled_parser_overrides(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HARBORRAG_PAGE_READER_URL", raising=False)
    with caplog.at_level(logging.INFO, logger="harborrag.runtime.config.parsers"):
        catalog = load_parser_catalog(SHIPPED_CATALOG)

    assert catalog.names() == catalog.names(enabled_only=True) == ["image", "pdf"]

    pdf_parser = catalog.build("pdf")
    assert isinstance(pdf_parser, HarborPDFParser)
    assert isinstance(pdf_parser.engine, OcrServerEngine)
    assert pdf_parser.engine.options == SHIPPED_READER

    image_parser = catalog.build("image")
    assert isinstance(image_parser, HarborImageParser)
    assert isinstance(image_parser.engine, OcrServerEngine)
    assert image_parser.engine.options == SHIPPED_READER

    registry = catalog.build_registry()
    assert catalog.build_registry() is not registry
    assert isinstance(registry.create("pdf"), HarborPDFParser)
    assert isinstance(registry.create("image"), HarborImageParser)
    assert registry.resolve("README.md", "text/markdown") is not None
    (loaded,) = [
        record
        for record in caplog.records
        if record.__dict__.get("event") == "config.parser_catalog_loaded"
    ]
    assert loaded.__dict__["definitions_count"] == 2
    assert loaded.__dict__["enabled_count"] == 2
    assert loaded.__dict__["config_path"].endswith("parsers.yaml")
    assert "dropped_fields" not in loaded.__dict__


@pytest.mark.parametrize(
    ("configured", "used"),
    [("http://localhost:8090/read", "http://localhost:8090/read"), ("  ", None)],
)
def test_page_reader_url_follows_the_environment_over_the_catalog_default(
    monkeypatch: pytest.MonkeyPatch, configured: str, used: str | None
) -> None:
    monkeypatch.setenv("HARBORRAG_PAGE_READER_URL", configured)

    catalog = load_parser_catalog(SHIPPED_CATALOG)

    assert [catalog.build(name).engine.options.url for name in ("pdf", "image")] == [used] * 2


def test_page_reader_is_the_same_for_pdfs_and_images() -> None:
    catalog = load_parser_catalog(SHIPPED_CATALOG)

    assert catalog.get("pdf").engine == catalog.get("image").engine


def test_setting_reference_to_an_unset_variable_without_a_default_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TEST_PAGE_READER_URL", raising=False)
    config_path = _write_config(
        tmp_path,
        """
        version: 1
        parsers:
          custom-image:
            parser: image
            engines:
              - backend: ocr-server
                settings:
                  url: ${TEST_PAGE_READER_URL}
        """,
    )

    with pytest.raises(ParserConfigurationError, match="TEST_PAGE_READER_URL"):
        load_parser_catalog(config_path)


def test_builds_the_configured_engine_with_its_options(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path,
        """
        version: 1
        parsers:
          custom-pdf:
            parser: pdf
            settings:
              min_content_chars: 40
            engines:
              - backend: OCR-Server
                settings:
                  url: https://reader.example.com/read
                  reader: reader-2.1
        """,
    )

    parser = load_parser_catalog(config_path).build("custom-pdf")

    assert isinstance(parser, HarborPDFParser)
    assert parser.config.min_content_chars == 40
    assert isinstance(parser.engine, OcrServerEngine)
    assert parser.engine.options == OcrServerConfig(
        url="https://reader.example.com/read", reader="reader-2.1"
    )


def test_build_allows_explicit_code_overrides() -> None:
    parser = load_parser_catalog(SHIPPED_CATALOG).build("pdf", overrides={"min_content_chars": 100})

    assert isinstance(parser, HarborPDFParser)
    assert (parser.config.min_content_chars, parser.config.max_pages) == (100, 200)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("parsers: {}", "version must be 1"),
        ("version: 2\nparsers: {}", "Unsupported parser configuration version"),
        (
            """
            version: 1
            parsers:
              broken:
                parser: unknown
            """,
            "unsupported parser",
        ),
        (
            """
            version: 1
            parsers:
              broken:
                parser: markdown
                settings:
                  profile: fast
            """,
            "unknown markdown setting",
        ),
        (
            """
            version: 1
            parsers:
              broken:
                parser: markdown
                engines:
                  - backend: ocr-server
            """,
            "engines only when parser is 'pdf' or 'image'",
        ),
        (
            """
            version: 1
            parsers:
              broken:
                parser: pdf
            """,
            "engines must be a list of exactly one engine; expected one of: ocr-server",
        ),
        (
            """
            version: 1
            parsers:
              broken:
                parser: image
                engines:
                  - backend: ocr-server
                  - backend: ocr-server
            """,
            "engines must be a list of exactly one engine",
        ),
        (
            """
            version: 1
            parsers:
              broken:
                parser: pdf
                engines:
                  - backend: docling
            """,
            "unsupported pdf backend 'docling'; expected one of: ocr-server",
        ),
        (
            """
            version: 1
            parsers:
              broken:
                parser: pdf
                engines:
                  - backend: ""
            """,
            "parser 'broken' engine must define a non-empty backend; expected one of: ocr-server",
        ),
        (
            """
            version: 1
            parsers:
              broken:
                parser: pdf
                engines:
                  - backend: ocr-server
                    settings:
                      do_ocr: true
                      reader: myna-ocr-1.0.0
            """,
            r"unknown ocr-server setting\(s\): do_ocr$",
        ),
        (
            """
            version: 1
            parsers:
              broken:
                parser: image
                settings:
                  ocr_engine: ocr-server
                engines:
                  - backend: ocr-server
            """,
            r"unknown image setting\(s\): ocr_engine$",
        ),
        (
            """
            version: 1
            parsers:
              broken:
                parser: pdf
                engines:
                  - backend: ocr-server
                    secrets:
                      password_env: PDF_PASSWORD
            """,
            "secrets",
        ),
    ],
)
def test_rejects_invalid_parser_configuration(
    tmp_path: Path,
    content: str,
    message: str,
) -> None:
    with pytest.raises(ParserConfigurationError, match=message):
        load_parser_catalog(_write_config(tmp_path, content))


def _page_reader_config(tmp_path: Path, settings: str) -> Path:
    return _write_config(
        tmp_path,
        f"""
        version: 1
        parsers:
          custom-pdf:
            parser: pdf
            engines:
              - backend: ocr-server
                settings: {settings}
        """,
    )


def _parser_settings_config(tmp_path: Path, parser: str, settings: str) -> Path:
    return _write_config(
        tmp_path,
        f"""
        version: 1
        parsers:
          custom:
            parser: {parser}
            settings: {settings}
            engines:
              - backend: ocr-server
        """,
    )


@pytest.mark.parametrize(
    ("settings", "named_in_error"),
    [
        ("{url: reader.example.com}", ("url", "http:// or https://", "got str")),
        ("{url: 'https://reader.example.com/read'}", ("reader", "name the page reader")),
        ("{url: 'https://reader.example.com/read', reader: 1.0}", ("reader", "text", "got 1.0")),
    ],
)
def test_load_parser_catalog_invalid_page_reader_setting_is_rejected(
    tmp_path: Path,
    settings: str,
    named_in_error: tuple[str, ...],
) -> None:
    config_path = _page_reader_config(tmp_path, settings)

    with pytest.raises(ParserConfigurationError) as error:
        load_parser_catalog(config_path)

    message = str(error.value)
    assert "parser 'custom-pdf' engine (ocr-server)" in message
    assert [name for name in named_in_error if name not in message] == []


@pytest.mark.parametrize(
    ("parser", "settings", "named_in_error"),
    [
        ("pdf", "{min_content_chars: -1}", ("min_content_chars", "at least 0", "got -1")),
        ("pdf", "{min_content_chars: abc}", ("min_content_chars", "an integer", "got 'abc'")),
        ("pdf", "{max_pages: 0}", ("max_pages", "at least 1", "got 0")),
        ("pdf", "{max_pages: abc}", ("max_pages", "an integer", "got 'abc'")),
        ("image", "{max_pixels: 0}", ("max_pixels", "at least 1", "got 0")),
        ("image", "{enabled: 5}", ("enabled", "true or false", "got 5")),
    ],
)
def test_load_parser_catalog_invalid_parser_setting_value_is_rejected(
    tmp_path: Path,
    parser: str,
    settings: str,
    named_in_error: tuple[str, ...],
) -> None:
    config_path = _parser_settings_config(tmp_path, parser, settings)

    with pytest.raises(ParserConfigurationError) as error:
        load_parser_catalog(config_path)

    message = str(error.value)
    assert f"Parser 'custom' has an invalid {parser} setting" in message
    assert [name for name in named_in_error if name not in message] == []


@pytest.mark.parametrize(
    ("parser", "settings", "kept"),
    [
        (
            "pdf",
            "{min_content_chars: 0, max_pages: null}",
            {"min_content_chars": 0, "max_pages": None},
        ),
        (
            "image",
            "{enabled: false, max_pixels: null}",
            {"enabled": False, "max_pixels": None},
        ),
    ],
)
def test_load_parser_catalog_permitted_parser_setting_values_are_kept(
    tmp_path: Path,
    parser: str,
    settings: str,
    kept: dict[str, object],
) -> None:
    catalog = load_parser_catalog(_parser_settings_config(tmp_path, parser, settings))

    assert dict(catalog.get("custom").settings) == kept


def test_parser_definition_repr_hides_settings() -> None:
    definition = ParserDefinition(
        name="secretive",
        parser="pdf",
        settings={"api_key": "super-secret-value"},
    )

    representation = repr(definition)

    assert "super-secret-value" not in representation
    assert "secretive" in representation


def test_page_engine_definition_repr_hides_settings() -> None:
    engine = PageEngineDefinition(
        backend="ocr-server",
        settings={"url": "https://reader:secret@ocr.example.test"},
    )

    representation = repr(engine)

    assert "ocr.example.test" not in representation
    assert "ocr-server" in representation


@pytest.mark.parametrize(
    ("first", "second", "family"),
    [
        ("docx", "epub", "document"),
        ("csv", "excel", "spreadsheet"),
        ("html", "markdown", "markup"),
    ],
)
def test_load_parser_catalog_two_enabled_definitions_of_one_family_are_rejected(
    tmp_path: Path,
    first: str,
    second: str,
    family: str,
) -> None:
    config_path = _write_config(
        tmp_path,
        f"""
        version: 1
        parsers:
          first-definition:
            parser: {first}
          second-definition:
            parser: {second}
        """,
    )

    with pytest.raises(ParserConfigurationError) as error:
        load_parser_catalog(config_path)

    message = str(error.value)
    assert "'first-definition' and 'second-definition'" in message
    assert f"family {family!r}" in message


def test_load_parser_catalog_disabled_definition_of_a_configured_family_is_kept(
    tmp_path: Path,
) -> None:
    config_path = _write_config(
        tmp_path,
        """
        version: 1
        parsers:
          active-pdf:
            parser: pdf
            engines:
              - backend: ocr-server
          standby-pdf:
            parser: pdf
            enabled: false
            engines:
              - backend: ocr-server
        """,
    )

    catalog = load_parser_catalog(config_path)

    assert catalog.names(enabled_only=True) == ["active-pdf"]
    assert catalog.names() == ["active-pdf", "standby-pdf"]


def test_build_registry_two_enabled_definitions_made_in_code_are_rejected(
    tmp_path: Path,
) -> None:
    engine = PageEngineDefinition("ocr-server")
    catalog = ParserCatalog(
        {name: ParserDefinition(name, "pdf", engine=engine) for name in ("first", "second")},
        source_path=tmp_path / "parsers.yaml",
        version=1,
    )

    with pytest.raises(ParserConfigurationError, match="both configure family"):
        catalog.build_registry()


@pytest.mark.parametrize("parser", supported_parser_names())
def test_parser_family_is_the_family_a_definition_builds(parser: str) -> None:
    engine = PageEngineDefinition("ocr-server") if parser in {"image", "pdf"} else None

    built = ParserDefinition("custom", parser, engine=engine).build()

    assert parser_family(parser) == built.parser_name


_FORMAT_PARSER_SAMPLE_FILES = {
    "csv": "a.csv",
    "docx": "a.docx",
    "epub": "a.epub",
    "excel": "a.xlsx",
    "html": "a.html",
    "json": "a.json",
    "markdown": "a.md",
    "pptx": "a.pptx",
    "text": "a.txt",
}


def _single_engine_family(
    registry: HarborParserRegistry,
    filename: str,
) -> HarborSingleEngineFamilyParser:
    family = registry.resolve(filename, None)
    assert isinstance(family, HarborSingleEngineFamilyParser)
    return family


def _engine_names(family: HarborSingleEngineFamilyParser) -> list[str]:
    return sorted(engine.name for engine in family.engines)


def test_format_parser_samples_cover_every_parser_type_without_a_page_engine() -> None:
    assert sorted(_FORMAT_PARSER_SAMPLE_FILES) == [
        name for name in supported_parser_names() if name not in {"image", "pdf"}
    ]


@pytest.mark.parametrize(
    ("parser", "sample_file"),
    sorted(_FORMAT_PARSER_SAMPLE_FILES.items()),
)
def test_build_registry_one_format_definition_keeps_every_route_of_its_family(
    tmp_path: Path,
    parser: str,
    sample_file: str,
) -> None:
    config_path = _write_config(
        tmp_path,
        f"""
        version: 1
        parsers:
          custom:
            parser: {parser}
        """,
    )
    default_family = _single_engine_family(HarborParserFactory().create_registry(), sample_file)

    family = _single_engine_family(load_parser_catalog(config_path).build_registry(), sample_file)

    assert family.extensions == default_family.extensions
    assert family.mime_types == default_family.mime_types
    assert _engine_names(family) == _engine_names(default_family)


def _registries(tmp_path: Path) -> list[Path]:
    """The shipped catalog, and one that leaves PDFs and images to the defaults."""
    return [SHIPPED_CATALOG, _write_config(tmp_path, "version: 1\nparsers: {}\n")]


def test_build_registry_max_pages_caps_the_pdf_family(tmp_path: Path) -> None:
    for catalog in map(load_parser_catalog, _registries(tmp_path)):
        assert catalog.build_registry(max_pages=5).create("pdf").config.max_pages == 5


def test_build_registry_switch_for_images_reaches_only_the_image_family(tmp_path: Path) -> None:
    for catalog in map(load_parser_catalog, _registries(tmp_path)):
        registry = catalog.build_registry(ocr_enabled=False)

        assert registry.create("image").config.enabled is False
        assert registry.create("pdf").config == PDFParserConfig()


def test_build_registry_without_overrides_keeps_the_yaml_settings() -> None:
    registry = load_parser_catalog(SHIPPED_CATALOG).build_registry()

    assert registry.create("image").config.enabled is True
    assert registry.create("pdf").config.max_pages == 200


@pytest.mark.parametrize("parser", ["pdf", "image"])
def test_a_rejected_page_reader_url_is_not_shown(tmp_path: Path, parser: str) -> None:
    """A page reader URL can hold a credential, so the error names only the value's type."""
    config_path = _write_config(
        tmp_path,
        f"""
        version: 1
        parsers:
          custom:
            parser: {parser}
            engines:
              - backend: ocr-server
                settings:
                  url: [https://reader:synthetic-secret@page-reader/read]
        """,
    )

    with pytest.raises(ParserConfigurationError, match="url must be .*got list") as error:
        load_parser_catalog(config_path)

    assert "synthetic-secret" not in str(error.value)
