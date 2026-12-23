from __future__ import annotations

import os
import stat
import zipfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from harborrag_adapters.parsers.common.limits import SPREADSHEET_MAX_CELLS, SPREADSHEET_MAX_ROWS
from harborrag_adapters.parsers.errors import ParseError, PasswordProtectedError
from harborrag_core.domain.parser import ParseInput

DEFAULT_MAX_INPUT_BYTES = 128 * 1024 * 1024  # 128 MiB raw input
MAX_ARCHIVE_MEMBERS = 5_000
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 256 * 1024 * 1024  # 256 MiB total
MAX_ARCHIVE_COMPRESSION_RATIO = 100  # per-member uncompressed / compressed
MAX_TABLE_ROWS = 100_000
MAX_TABLE_CELLS = 1_000_000
MAX_OUTPUT_CHARACTERS = 16 * 1024 * 1024
_OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ENCRYPTION_STREAMS = (
    "EncryptedPackage".encode("utf-16-le"),
    "EncryptionInfo".encode("utf-16-le"),
)


@dataclass(slots=True)
class ParseResourceBudget:
    """Track materialized parser output before it can exhaust worker memory."""

    max_rows: int = MAX_TABLE_ROWS
    max_cells: int = MAX_TABLE_CELLS
    max_output_characters: int = MAX_OUTPUT_CHARACTERS
    rows: int = 0
    cells: int = 0
    output_characters: int = 0

    @classmethod
    def for_spreadsheet(cls) -> ParseResourceBudget:
        """Return the budget of one workbook or CSV file: 50,000 rows and 200,000 cells."""
        return cls(max_rows=SPREADSHEET_MAX_ROWS, max_cells=SPREADSHEET_MAX_CELLS)

    def consume_row(self, cell_count: int, *, output_characters: int = 0) -> None:
        """Account for one tabular row and its rendered text atomically."""

        next_rows = self.rows + 1
        next_cells = self.cells + cell_count
        next_output = self.output_characters + output_characters
        if next_rows > self.max_rows:
            raise ParseError(f"Table row count exceeds parser limit {self.max_rows}")
        if next_cells > self.max_cells:
            raise ParseError(f"Table cell count exceeds parser limit {self.max_cells}")
        if next_output > self.max_output_characters:
            raise ParseError(f"Parser output exceeds character limit {self.max_output_characters}")
        self.rows = next_rows
        self.cells = next_cells
        self.output_characters = next_output

    def consume_output(self, character_count: int) -> None:
        """Account for non-tabular rendered output."""

        next_output = self.output_characters + character_count
        if next_output > self.max_output_characters:
            raise ParseError(f"Parser output exceeds character limit {self.max_output_characters}")
        self.output_characters = next_output


@contextmanager
def wrap_parse_errors(engine: str) -> Generator[None, None, None]:
    """Normalize third-party parsing failures into :class:`ParseError`.

    Concrete parsers wrap the library call so that malformed/corrupt/encrypted
    inputs surface as the documented expected exception (with the original
    preserved as ``__cause__``) instead of leaking a zoo of library-specific
    types (``BadZipFile``, ``RecursionError``, ``csv.Error`` …) that callers
    cannot catch to quarantine bad documents. Genuine programming errors are
    intentionally NOT swallowed. The message names the library error's class
    only, since its text can quote a path or the document's bytes.
    """
    try:
        yield
    except ParseError:
        raise
    except (
        zipfile.BadZipFile,
        ValueError,
        KeyError,
        OSError,
        RecursionError,
    ) as exc:
        raise ParseError(f"{engine} failed to parse input: {type(exc).__name__}") from exc


def guard_input_size(data: bytes, *, max_bytes: int = DEFAULT_MAX_INPUT_BYTES) -> bytes:
    """Reject oversized raw inputs before a parser materializes them further."""
    if len(data) > max_bytes:
        raise ParseError(f"Input size {len(data)} exceeds max_input_bytes {max_bytes}")
    return data


def guard_parse_input_size(
    value: ParseInput,
    *,
    max_bytes: int = DEFAULT_MAX_INPUT_BYTES,
) -> None:
    """Reject an oversized ``ParseInput`` without reading it into memory first.

    Stats a path-backed input instead of reading it, so checking the size
    doesn't itself become the unbounded read this guards against. In-memory
    content is already resident, so its length is checked directly.
    """
    if isinstance(value.content, bytes):
        guard_input_size(value.content, max_bytes=max_bytes)
        return
    if isinstance(value.content, str):
        guard_input_size(value.content.encode("utf-8"), max_bytes=max_bytes)
        return
    if value.path is not None:
        size = guarded_path_size(Path(value.path))
        if size > max_bytes:
            raise ParseError(f"Input size {size} exceeds max_input_bytes {max_bytes}")


def parse_input_is_empty(value: ParseInput) -> bool:
    """Detect a 0-byte source without reading a path-backed input into memory."""
    if isinstance(value.content, bytes):
        return not value.content
    if isinstance(value.content, str):
        return not value.content
    if value.path is not None:
        return guarded_path_size(Path(value.path)) == 0
    return False


def guarded_path_size(path: Path) -> int:
    """Return a regular file's size from the opened descriptor, without following links.

    Raises:
        OSError: The path cannot be opened. It keeps the errno and leaves the path out.
        ParseError: The path is not a regular file.
    """

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise OSError(error.errno, error.strerror) from None
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode):
            raise ParseError("Parser path input must be a regular file")
        return details.st_size
    finally:
        os.close(descriptor)


def open_guarded_zip(data: bytes) -> zipfile.ZipFile:
    """Open a zip container after rejecting decompression-bomb shapes.

    EPUB/DOCX/PPTX/XLSX are all zip containers. Without member-count, total
    uncompressed-size, and per-member ratio checks a few-KB upload can inflate
    to gigabytes in memory. This validates the central directory *before* any
    member is read. Errors leave member names out, since an embedded file keeps
    its own name.

    The sizes are the ones the archive declares. A member that unpacks to more
    than it declares gains nothing: Python's ``zipfile`` stops at the declared
    size, and AnyDoc refuses the file.
    """
    archive = zipfile.ZipFile(BytesIO(data))
    infos = archive.infolist()
    if len(infos) > MAX_ARCHIVE_MEMBERS:
        archive.close()
        raise ParseError(f"Archive has {len(infos)} members (max {MAX_ARCHIVE_MEMBERS})")
    total = 0
    for info in infos:
        total += info.file_size
        if total > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
            archive.close()
            raise ParseError(
                f"Archive uncompressed size exceeds {MAX_ARCHIVE_UNCOMPRESSED_BYTES} bytes"
            )
        if info.compress_size > 0:
            ratio = info.file_size / info.compress_size
            if ratio > MAX_ARCHIVE_COMPRESSION_RATIO:
                archive.close()
                raise ParseError(
                    f"Archive member compression ratio {ratio:.0f} exceeds "
                    f"{MAX_ARCHIVE_COMPRESSION_RATIO}"
                )
        elif info.file_size > 0:
            # compress_size == 0 with a non-zero claimed uncompressed size is
            # an effectively infinite ratio (a handful of stored/degenerate
            # bytes inflating to arbitrary size) and is itself a classic
            # zip-bomb signature, so it's rejected outright rather than
            # silently skipping the ratio check as before.
            archive.close()
            raise ParseError(
                f"Archive member claims {info.file_size} uncompressed bytes from 0 compressed bytes"
            )
    return archive


def is_ole_file(data: bytes) -> bool:
    """Tell whether the bytes are an OLE file, the container of Office 97 to 2003 files."""
    return data.startswith(_OLE_SIGNATURE)


def raise_if_password_protected_document(
    data: bytes, *, archive: zipfile.ZipFile | None = None
) -> None:
    """Refuse an encrypted Office package before a parser library opens it.

    An encrypted ``.docx``, ``.xlsx`` or ``.pptx`` is an OLE file holding two
    known streams. Some programs encrypt the members of a ZIP package instead.

    Args:
        data: The file.
        archive: The same file opened as a ZIP archive, when it is one.

    Raises:
        PasswordProtectedError: The file is encrypted in one of these two ways.
    """
    encrypted_package = is_ole_file(data) and all(name in data for name in _ENCRYPTION_STREAMS)
    if encrypted_package or (
        archive is not None and any(info.flag_bits & 0x1 for info in archive.infolist())
    ):
        raise PasswordProtectedError("The file is password-protected")
