from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


@contextmanager
def materialized_pdf_path(data: bytes) -> Generator[Path, None, None]:
    """Yield a private file holding ``data``, for an engine that reads a path."""
    with TemporaryDirectory(prefix="harborrag-pdf-") as directory:
        path = Path(directory) / "document.pdf"
        path.write_bytes(data)
        yield path
