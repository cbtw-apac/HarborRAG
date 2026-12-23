"""PDF temp-file materialization hardening tests."""

from __future__ import annotations

import pytest

from harborrag_adapters.parsers.pdf.resources import materialized_pdf_path

pytestmark = [pytest.mark.unit, pytest.mark.blackbox]


def test_materialized_pdf_path_is_a_private_file_that_goes_away() -> None:
    with materialized_pdf_path(b"%PDF-1.4 fake") as path:
        assert path.name == "document.pdf"
        assert path.parent.name.startswith("harborrag-pdf-")
        assert path.read_bytes() == b"%PDF-1.4 fake"

    assert not path.parent.exists()
