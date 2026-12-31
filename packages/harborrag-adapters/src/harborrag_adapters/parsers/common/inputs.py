"""What a parser is given: the file's name, suffix, media type, bytes, text and metadata."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from harborrag_adapters.parsers.common.models import ParseRequest
from harborrag_adapters.parsers.common.validation import (
    DEFAULT_MAX_INPUT_BYTES,
    guard_input_size,
)
from harborrag_adapters.parsers.errors import ParseError, TextDecodingError
from harborrag_core.domain import ParseInput

_MAX_PATH_STRING_LENGTH = 260

# charset_normalizer scores every single-byte codepage guess as low-chaos,
# since those codepages accept virtually any byte value: a handful of
# corrupted bytes inside an otherwise-ASCII document gets the same "confident"
# score as a genuine legacy-encoded document. Chaos/coherence can't tell them
# apart, so we gate on how much of the document is actually non-ASCII: a real
# Cyrillic/Greek/etc. document is overwhelmingly non-ASCII, while corrupted
# UTF-8 is overwhelmingly ASCII with a few stray bad bytes.
_MIN_NON_ASCII_RATIO_FOR_LEGACY_ENCODING = 0.1

# cp1250 (Central European) and cp1252 (Western European / "Latin-1"-ish) map
# the ASCII range identically and both accept almost any byte in 0x80-0xFF,
# so charset_normalizer frequently scores a genuine cp1252 document as an
# exact tie against cp1250 and its internal tie-break doesn't reliably land
# on cp1252 -- the far more common legacy default. This is scoped tightly to
# that specific confusion pair (not "any single-byte codepage") because
# forcing cp1252 as a candidate for an unrelated script (Cyrillic, Greek,
# Baltic, ...) can tie or win on chaos while being a worse decode overall;
# limiting the re-check to documents charset_normalizer already called
# cp1250 avoids ever touching those.
_CP1250_CP1252_CONFUSION_PAIR = ("cp1250", "cp1252")


def coerce_parse_input(
    value: Any,
    *,
    allow_path_strings: bool = False,
) -> ParseInput:
    """Normalize adapter inputs without placing filesystem policy in core."""
    if isinstance(value, ParseInput):
        return value
    if isinstance(value, bytes):
        return ParseInput(content=value)
    if isinstance(value, Path):
        return ParseInput(path=value)
    if isinstance(value, str):
        path = _existing_path(value) if allow_path_strings else None
        return ParseInput(path=path) if path is not None else ParseInput(content=value)

    text_method = getattr(value, "text", None)
    content = getattr(value, "content", None)
    if content is None and callable(text_method):
        content = text_method()
    metadata = getattr(value, "metadata", {}) or {}
    return ParseInput(
        path=getattr(value, "path", None),
        content=content,
        filename=(
            getattr(value, "filename", None)
            or getattr(value, "file_name", None)
            or _name_from_metadata(metadata)
            or _name_from(getattr(value, "source", None))
            or _name_from(getattr(value, "source_id", None))
        ),
        content_type=getattr(value, "content_type", None),
        metadata=dict(metadata),
    )


def parse_input_suffix(value: ParseInput) -> str:
    """Return the normalized filename suffix used for parser routing."""
    return filename_suffix(value.filename or value.path)


def filename_suffix(candidate: str | Path | None) -> str:
    """Return a name's routing suffix, tolerating surrounding whitespace.

    Interior spaces are ordinary in real upload names -- `Q3 design review.pdf`
    -- and never affect the suffix. Surrounding whitespace does: `Path` keeps it,
    so `"Resume.pdf "` yields `".pdf "`, which matches no registered extension and
    silently downgrades routing to the media type. Both ends are trimmed, on the
    name and on the suffix, so a trailing space or newline cannot lose the route.
    """

    if candidate is None:
        return ""
    text = str(candidate).strip()
    return Path(text).suffix.strip().lower() if text else ""


def normalize_suffix(value: str) -> str:
    """Normalize parser suffix declarations to lowercased dot-prefixed values."""
    value = value.strip().lower()
    if not value:
        return value
    return value if value.startswith(".") else f".{value}"


def input_suffix(value: Any) -> str:
    """Best-effort suffix extraction from parser inputs or raw documents."""
    if isinstance(value, ParseInput):
        return parse_input_suffix(value)
    for attribute in ("file_name", "filename", "path", "source", "source_id"):
        candidate = getattr(value, attribute, None)
        if candidate:
            suffix = Path(str(candidate)).suffix.lower()
            if suffix:
                return suffix
    return ""


def input_content_type(value: Any) -> str:
    """Normalize a MIME type and strip optional parameters."""
    content_type = getattr(value, "content_type", "") or ""
    return str(content_type).partition(";")[0].strip().lower()


def parse_metadata(value: ParseInput, **extra: Any) -> dict[str, Any]:
    metadata = {
        **value.metadata,
        "filename": value.filename,
        "content_type": value.content_type,
        **extra,
    }
    return {key: item for key, item in metadata.items() if item is not None}


def request_to_parse_input(request: ParseRequest) -> ParseInput:
    content = request.options.get("content")
    if content is not None and not isinstance(content, (bytes, str)):
        raise TypeError("ParseRequest options.content must be bytes or text")

    parsed_uri = urlparse(request.source_uri)
    path: Path | None = None
    if content is None and parsed_uri.scheme == "file":
        path = Path(unquote(parsed_uri.path))
    elif content is None and not parsed_uri.scheme:
        path = Path(request.source_uri)
    elif content is None:
        raise ValueError("Remote ParseRequest sources require caller-provided options.content")

    metadata = request.options.get("metadata", {})
    if not isinstance(metadata, dict):
        raise TypeError("ParseRequest options.metadata must be a mapping")
    return ParseInput(
        path=path,
        content=content,
        filename=request.filename,
        content_type=request.mime_type,
        metadata=dict(metadata),
    )


def read_parse_input_bytes(
    value: ParseInput,
    *,
    max_bytes: int = DEFAULT_MAX_INPUT_BYTES,
) -> bytes:
    """Load and cache parser bytes through one capped, descriptor-bound read."""
    if isinstance(value.content, bytes):
        return guard_input_size(value.content, max_bytes=max_bytes)
    if isinstance(value.content, str):
        return guard_input_size(value.content.encode("utf-8"), max_bytes=max_bytes)
    if value.path is not None:
        data = _read_guarded_path(Path(value.path), max_bytes=max_bytes)
        # ParseInput is deliberately mutable. Caching creates one immutable
        # snapshot for fallback engines and prevents a path swap between tries.
        value.content = data
        return data
    raise ValueError("ParseInput has no readable bytes")


def _read_guarded_path(path: Path, *, max_bytes: int) -> bytes:
    """Read a regular file through one descriptor; errors leave the path out, cause included."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise ParseError(
            f"Parser path input could not be opened safely: {type(error).__name__}"
        ) from None
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode):
            raise ParseError("Parser path input must be a regular file")
        if details.st_size > max_bytes:
            raise ParseError(f"Input size {details.st_size} exceeds max_input_bytes {max_bytes}")
        with os.fdopen(descriptor, "rb", closefd=False) as file:
            data = file.read(max_bytes + 1)
        return guard_input_size(data, max_bytes=max_bytes)
    finally:
        os.close(descriptor)


def read_parse_input_text(value: ParseInput, encoding: str | None = None) -> str:
    """Decode parser input with deterministic BOM handling.

    Text-based formats (Markdown, HTML, JSON, ...) are a deterministic UTF
    input boundary: falling back to a statistical single-byte detector (e.g.
    `charset_normalizer`) when UTF-8 decoding fails can turn corrupt UTF-8
    into valid-looking but incorrect text (commonly Cyrillic CP1251, since it
    maps every byte value) instead of surfacing the corruption. Callers
    should catch `UnicodeDecodeError` and raise a typed parse error.
    """
    if isinstance(value.content, str):
        return value.content
    data = read_parse_input_bytes(value)
    if encoding:
        return _decode_with_explicit_encoding(data, encoding)
    bom_text = _decode_bom(data)
    if bom_text is not None:
        return bom_text
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return _decode_with_legacy_detection(data)


def _decode_with_explicit_encoding(data: bytes, encoding: str) -> str:
    try:
        return data.decode(encoding)
    except UnicodeDecodeError as error:
        raise TextDecodingError(byte_length=len(data), guessed_encoding=encoding) from error


def _decode_bom(data: bytes) -> str | None:
    """Decode a BOM-declared encoding, if present. Returns None if absent/undecodable."""
    for candidate in ("utf-8-sig", "utf-16"):
        if _has_bom(data, candidate):
            try:
                return data.decode(candidate)
            except UnicodeDecodeError:
                return None
    return None


def _decode_with_legacy_detection(data: bytes) -> str:
    """Fall back to charset_normalizer, but only trust guesses with enough signal.

    Multi-byte guesses (UTF-16/UTF-32/Shift-JIS/...) are trusted outright:
    their code units impose enough structure that a confident match on
    corrupted-but-mostly-ASCII bytes practically never happens. Single-byte
    codepage guesses (cp1251, cp1250, ...) get no such structural check for
    free -- see :func:`_is_plausible_legacy_encoding` -- so they're gated on
    non-ASCII byte density instead. Before that gate runs, a cp1250 guess is
    specifically re-checked against cp1252 -- see
    :func:`_resolve_cp1250_cp1252_confusion`.

    Raises :class:`TextDecodingError` instead of returning an unreliable guess.
    """
    guessed_encoding: str | None = None
    try:
        from charset_normalizer import from_bytes

        best = from_bytes(data).best()
        best = _resolve_cp1250_cp1252_confusion(data, best)
        if best is not None:
            guessed_encoding = str(best.encoding)
            if best.multi_byte_usage or _is_plausible_legacy_encoding(data):
                return str(best)
    except ImportError:
        pass
    raise TextDecodingError(byte_length=len(data), guessed_encoding=guessed_encoding)


def _resolve_cp1250_cp1252_confusion(data: bytes, best: Any) -> Any:
    """Prefer cp1252 over a cp1250 guess when the two are an actual tie.

    Only triggers when charset_normalizer's unconstrained guess is cp1250:
    genuine cp1252 documents that get mis-guessed land there, and this never
    fires for any other codepage, so unrelated scripts (Cyrillic, Greek,
    Baltic, ...) are never re-scored against cp1252. Swaps in cp1252 only
    when it scores no worse on both chaos and coherence -- genuine cp1250
    text (Polish, Czech, ...) scores strictly worse under cp1252 and is left
    untouched.
    """
    if best is None or best.encoding not in _CP1250_CP1252_CONFUSION_PAIR:
        return best
    if best.encoding == "cp1252":
        return best
    from charset_normalizer import from_bytes

    preferred = from_bytes(data, cp_isolation=["cp1252"]).best()
    if (
        preferred is not None
        and preferred.chaos <= best.chaos
        and preferred.coherence >= best.coherence
    ):
        return preferred
    return best


def _is_plausible_legacy_encoding(data: bytes) -> bool:
    """Reject low-signal encoding guesses for mostly-ASCII corrupted UTF-8.

    Single-byte legacy codepages (cp1251, cp1252, ...) accept almost any byte
    value, so charset_normalizer reports the same low-chaos "confident" score
    for a genuine legacy-encoded document as it does for a handful of invalid
    bytes sitting inside otherwise-valid ASCII text. A real legacy-encoded
    document is overwhelmingly non-ASCII; corrupted UTF-8 is not.
    """
    if not data:
        return False
    non_ascii = sum(1 for byte in data if byte >= 0x80)
    return (non_ascii / len(data)) >= _MIN_NON_ASCII_RATIO_FOR_LEGACY_ENCODING


def _has_bom(data: bytes, encoding: str) -> bool:
    if encoding == "utf-8-sig":
        return data.startswith(b"\xef\xbb\xbf")
    if encoding == "utf-16":
        return data.startswith((b"\xff\xfe", b"\xfe\xff"))
    return False


# Only keys that name a file. Jira and Confluence documents also carry `title`
# (an issue summary or page title), and "Crash loading config.yaml" read as a
# filename would route a Markdown issue to the YAML parser.
_FILENAME_METADATA_KEYS = ("filename", "file_name")


def _name_from_metadata(metadata: Any) -> str | None:
    """Recover the source's own file name, which routes better than its URI.

    A connector records the real upload name here -- `Q3 design review.pdf` --
    while `source` is a permalink whose last segment carries no suffix at all
    (`.../browse/DEMO-1#attachment-397115`). The extension router covers roughly
    twice as many formats as the media-type router, and providers routinely
    report a generic type for user uploads, so dropping the name leaves only the
    weaker key and fails every format that just the suffix could have resolved.
    `classify_attachment` already admits attachments on the same principle.
    """

    if not hasattr(metadata, "get"):
        return None
    for key in _FILENAME_METADATA_KEYS:
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _name_from(value: Any) -> str | None:
    if not value:
        return None
    # A name recovered from a URI is percent-encoded, so a space arrives as %20
    # and would be carried into the parsed document's own filename.
    return Path(unquote(str(value))).name or None


def _existing_path(value: str) -> Path | None:
    if "\n" in value or len(value) >= _MAX_PATH_STRING_LENGTH:
        return None
    try:
        path = Path(value)
    except OSError:
        return None
    return path if path.exists() else None
