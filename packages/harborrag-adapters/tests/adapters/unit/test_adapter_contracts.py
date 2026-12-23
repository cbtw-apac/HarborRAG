from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from harborrag_adapters.connectors.base import BaseConnector
from harborrag_adapters.parsers.common.base import HarborParserEngine
from harborrag_adapters.parsers.markup.engines.markdown.engine import MarkdownMarkupEngine
from harborrag_core.domain.raw_document import RawDocument
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion.connector_contracts import ConnectorCapabilities, ConnectorQuery

pytestmark = pytest.mark.unit

DEFAULT_TEST_TEXT = "# Mock Document\n\nBody"


class ExampleLocalTextFileConnector(BaseConnector):
    provider_name = "test_local_text"
    capabilities = ConnectorCapabilities(sync=True, full_sync=True, local_files=True)

    def __init__(self, root: str | Path, *, pattern: str = "*.md") -> None:
        self.root = Path(root)
        self.pattern = pattern

    def discover(self, query: ConnectorQuery | None = None):
        pattern = query.pattern if query and query.pattern else self.pattern
        for path in sorted(self.root.rglob(pattern)):
            if path.is_file():
                yield SourceRecord(
                    id=path.resolve().as_uri(),
                    source_type="text/markdown",
                    locator=str(path.resolve()),
                    metadata={"relative_path": str(path.relative_to(self.root))},
                )

    def load(self, record: SourceRecord):
        path = Path(record.locator)
        return RawDocument(
            id=record.id,
            source=record.locator,
            content=path.read_text(encoding="utf-8"),
            content_type="text/markdown",
            metadata=dict(record.metadata),
        )


class BrokenConnector(BaseConnector):
    provider_name = "broken"

    def discover(self):
        return super().discover()

    def load(self, record):
        return super().load(record)


class BrokenParser(HarborParserEngine):
    parser_name = "broken"

    def parse(self, raw):
        return super().parse(raw)


@pytest.mark.whitebox
def test_implemented_base_methods_raise_not_implemented():
    with pytest.raises(NotImplementedError):
        list(BrokenConnector().discover())
    with pytest.raises(NotImplementedError):
        BrokenConnector().load(SourceRecord("x", "kind", "locator"))
    with pytest.raises(NotImplementedError):
        BrokenParser().parse(RawDocument("x", "src", "text", "text/plain"))


@pytest.mark.whitebox
def test_repository_contracts_are_abstract():
    from harborrag_adapters.repositories.object_store.base import HarborObjectStore
    from harborrag_adapters.repositories.vector.base import HarborVectorRepository

    assert all(
        inspect.isabstract(contract)
        for contract in (
            HarborObjectStore,
            HarborVectorRepository,
        )
    )


@pytest.mark.blackbox
def test_connector_and_parser_work_together(tmp_path: Path):
    local = tmp_path / "doc.md"
    local.write_text("# Title\n\nBody", encoding="utf-8")

    connector = ExampleLocalTextFileConnector(tmp_path)
    raw = connector.load(next(connector.discover()))
    parsed = MarkdownMarkupEngine().parse(raw)

    assert raw.text().startswith("# Title")
    assert [element.type for element in parsed.elements] == ["heading", "paragraph"]
