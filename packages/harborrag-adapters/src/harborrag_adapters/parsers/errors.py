from __future__ import annotations

from pathlib import PurePath

from harborrag_core.contracts.errors import HarborConfigurationError, HarborUnavailableError
from harborrag_core.ingestion import ParserRejectedDocumentError, UnsupportedDocumentError


class ParseError(ParserRejectedDocumentError, RuntimeError):
    """Raised when a parser cannot extract text from an input it owns."""


class ParserUnavailableError(HarborConfigurationError):
    """The parser a file needs is not set up on this worker.

    The file itself is fine: reading it again works once the parser is installed
    and configured.
    """


class PageReaderDownError(HarborUnavailableError):
    """The page reader did not answer, so the file has not been read.

    The file itself is fine: reading it again works once the reader is back.
    """


class PasswordProtectedError(ParseError):
    """Raised when an encrypted document requires a password to be parsed."""


class UnsupportedFormatError(UnsupportedDocumentError, ParseError):
    """Raised when no registered parser supports an input."""


class UnsupportedParserError(UnsupportedFormatError):
    """Raised when no parser family owns a filename or MIME type.

    The message names the file's suffix only; the name stays on ``filename``.
    """

    def __init__(self, *, filename: str | None, mime_type: str | None) -> None:
        suffix = PurePath(filename.strip()).suffix.strip().lower() if filename else ""
        super().__init__(
            f"No parser family registered for suffix={suffix!r} mime_type={mime_type!r}."
        )
        self.filename = filename
        self.mime_type = mime_type


class UnsupportedParserEngineError(ParseError):
    """Raised when a family cannot resolve a requested provider engine."""

    def __init__(self, *, family: str, engine: str) -> None:
        super().__init__(f"Unknown {family} parser engine: {engine!r}")
        self.family = family
        self.engine = engine


class MaxPagesExceededError(ParseError):
    """A PDF has more pages than the configured limit.

    Args:
        page_count: Pages the PDF has.
        max_pages: Most pages allowed.

    Attributes:
        page_count: Pages the PDF has.
        max_pages: Most pages allowed.
    """

    def __init__(self, *, page_count: int, max_pages: int) -> None:
        super().__init__(
            f"Document has {page_count} pages, exceeds configured max_pages {max_pages}."
        )
        self.page_count = page_count
        self.max_pages = max_pages


class MaxPixelsExceededError(ParseError):
    """An image has more pixels than the configured limit.

    Args:
        max_pixels: Most pixels allowed.
        width: Width in pixels, when the image reported it.
        height: Height in pixels, when the image reported it.
        more_than: Pixels the image certainly exceeds, when it was refused before
            reporting its size.

    Attributes:
        max_pixels: Most pixels allowed.
        pixel_count: Pixels the image has, or None when it was refused before
            reporting its size.
    """

    def __init__(
        self,
        *,
        max_pixels: int,
        width: int | None = None,
        height: int | None = None,
        more_than: int | None = None,
    ) -> None:
        if width is not None and height is not None:
            pixel_count: int | None = width * height
            subject = f"Image {width}x{height} ({pixel_count} pixels)"
        else:
            pixel_count = None
            subject = f"Image of more than {more_than} pixels" if more_than else "Image"
        super().__init__(f"{subject} exceeds max_pixels {max_pixels}.")
        self.pixel_count = pixel_count
        self.max_pixels = max_pixels


class UnreadableImageError(ParseError):
    """A file that no supported image format can open.

    Args:
        size_bytes: Size of the file.

    Attributes:
        size_bytes: Size of the file.
    """

    def __init__(self, *, size_bytes: int) -> None:
        super().__init__(
            f"Cannot decode image ({size_bytes} bytes) as a supported image format; "
            "the file may be corrupt, truncated, or not actually an image."
        )
        self.size_bytes = size_bytes


class EncryptedPdfError(ParseError):
    """A PDF that opens only with a password."""


class TextDecodingError(ParseError):
    """Raised when input bytes cannot be confidently decoded as text.

    Statistical encoding detection (e.g. charset_normalizer) can report a
    low-risk guess for byte sequences that are actually corrupted UTF-8 with
    only a handful of invalid bytes: single-byte legacy codepages accept
    almost any byte value, so a few bad bytes surrounded by ASCII text get
    "confidently" reinterpreted as unrelated characters (commonly Cyrillic
    under cp1251) instead of surfacing the corruption.
    """

    def __init__(self, *, byte_length: int, guessed_encoding: str | None = None) -> None:
        detail = (
            f" (best guess {guessed_encoding!r} was not trustworthy)" if guessed_encoding else ""
        )
        super().__init__(f"Could not confidently decode {byte_length} bytes as text{detail}.")
        self.byte_length = byte_length
        self.guessed_encoding = guessed_encoding
