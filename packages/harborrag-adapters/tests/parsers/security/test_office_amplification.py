"""Office files crafted to grow while they are read stop their own process, not the worker."""

from __future__ import annotations

import io
import re
import struct
import zipfile

import pytest
from cfb_writer import build_compound_file
from harbor_test_builders import build_docx_bytes, build_pptx_bytes, build_xlsx_bytes

from harborrag_adapters.parsers import HarborParserFactory
from harborrag_adapters.parsers.engines import anydoc as anydoc_engine
from harborrag_adapters.parsers.errors import ParseError
from harborrag_core.domain.parser import ParseInput

pytestmark = [pytest.mark.unit, pytest.mark.graybox]

_HEADER_TOKEN_PLAIN = 0xE391C05F
_RT_CURRENT_USER_ATOM = 0x0FF6
_RT_DOCUMENT = 0x03E8
_RT_NOTES = 0x03F0
_RT_PERSIST_DIRECTORY_ATOM = 0x1772
_RT_SLIDE = 0x03EE
_RT_SLIDE_ATOM = 0x03EF
_RT_SLIDE_LIST_WITH_TEXT = 0x0FF0
_RT_SLIDE_PERSIST_ATOM = 0x03F3
_RT_TEXT_BYTES_ATOM = 0x0FA8
_RT_USER_EDIT_ATOM = 0x0FF5
_SLIDE_LIST_NOTES = 2
_SLIDE_LIST_SLIDES = 0


def _record(record_type: int, payload: bytes, *, version: int = 0, instance: int = 0) -> bytes:
    return struct.pack("<HHI", (instance << 4) | version, record_type, len(payload)) + payload


def _container(record_type: int, *children: bytes, instance: int = 0) -> bytes:
    return _record(record_type, b"".join(children), version=0xF, instance=instance)


def _persist_atom(persist_id: int, slide_id: int) -> bytes:
    return _record(_RT_SLIDE_PERSIST_ATOM, struct.pack("<IIiI", persist_id, 0, 0, slide_id))


def _slide(text: str, notes_id: int = 0) -> bytes:
    atom = _record(_RT_SLIDE_ATOM, struct.pack("<I8sII", 0, b"\0" * 8, 0, notes_id), version=2)
    return _container(_RT_SLIDE, atom, _record(_RT_TEXT_BYTES_ATOM, text.encode("latin-1")))


def _presentation(
    containers: list[bytes],
    persist: dict[int, int],
    slide_atoms: list[bytes],
    notes_atoms: tuple[bytes, ...] = (),
) -> tuple[bytes, bytes]:
    """Lay out ``containers``; ``persist`` maps each persist id to a container index."""
    stream = bytearray()
    offsets = []
    for container in containers:
        offsets.append(len(stream))
        stream += container
    document_id = max(persist) + 1
    offsets.append(len(stream))
    stream += _container(
        _RT_DOCUMENT,
        _container(_RT_SLIDE_LIST_WITH_TEXT, *slide_atoms, instance=_SLIDE_LIST_SLIDES),
        _container(_RT_SLIDE_LIST_WITH_TEXT, *notes_atoms, instance=_SLIDE_LIST_NOTES),
    )
    mapping = {**{pid: offsets[index] for pid, index in persist.items()}, document_id: offsets[-1]}
    directory_offset = len(stream)
    stream += _record(
        _RT_PERSIST_DIRECTORY_ATOM,
        b"".join(struct.pack("<II", pid | (1 << 20), offset) for pid, offset in mapping.items()),
    )
    edit_offset = len(stream)
    edit = struct.pack("<II", 0, 0) + struct.pack("<III", 0, directory_offset, document_id)
    stream += _record(_RT_USER_EDIT_ATOM, edit + b"\0" * 8)
    current_user = _record(
        _RT_CURRENT_USER_ATOM, struct.pack("<III", 20, _HEADER_TOKEN_PLAIN, edit_offset)
    )
    return bytes(stream), current_user


def _parse(content: bytes, filename: str) -> str:
    registry = HarborParserFactory().create_registry()
    return registry.parse(ParseInput(content=content, filename=filename)).content


def _ppt(*args: object) -> bytes:
    stream, current_user = _presentation(*args)
    return build_compound_file({"PowerPoint Document": stream, "Current User": current_user})


def _repeated(package: bytes, part: str, entry: bytes, times: int) -> bytes:
    """Return the package with one list entry of ``part`` written many times over."""
    output = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(package)) as source,
        zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as target,
    ):
        for item in source.infolist():
            data = source.read(item)
            if item.filename == part:
                data = re.sub(entry, lambda match: match[0] * times, data, count=1)
            target.writestr(item.filename, data)
    return output.getvalue()


_LONG = "word " * 2_000
_ONE_SLIDE_LISTED_OFTEN = _ppt(
    [_slide(_LONG)], {1: 0}, [_persist_atom(1, 256 + index) for index in range(2_000)]
)


@pytest.mark.parametrize(
    ("content", "filename"),
    [
        pytest.param(_ONE_SLIDE_LISTED_OFTEN, "deck.ppt", id="ppt"),
        pytest.param(
            _repeated(build_pptx_bytes(_LONG), "ppt/presentation.xml", rb"<p:sldId [^>]*/>", 2_000),
            "deck.pptx",
            id="pptx",
        ),
        pytest.param(
            _repeated(
                build_xlsx_bytes([["Story", _LONG]]), "xl/workbook.xml", rb"<sheet [^>]*/>", 2_000
            ),
            "book.xlsx",
            id="xlsx",
        ),
    ],
)
def test_one_part_listed_many_times_exceeds_the_text_limit(content: bytes, filename: str) -> None:
    with pytest.raises(ParseError, match="character limit"):
        _parse(content, filename)


def test_a_file_that_needs_too_much_memory_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(anydoc_engine, "_MEMORY_BYTES", 60 * 1024**2)

    with pytest.raises(ParseError, match="anydoc failed to parse input"):
        _parse(_ONE_SLIDE_LISTED_OFTEN, "deck.ppt")


def test_a_file_that_takes_too_long_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(anydoc_engine, "_TIMEOUT_SECONDS", 0.001)

    with pytest.raises(ParseError, match="no result after"):
        _parse(build_docx_bytes("Text"), "plan.docx")


def test_slides_sharing_one_notes_page_carry_its_text_once() -> None:
    notes = _container(_RT_NOTES, _record(_RT_TEXT_BYTES_ATOM, b"N" * 500))
    content = _parse(
        _ppt(
            [_slide("first", notes_id=512), _slide("second", notes_id=512), notes],
            {1: 0, 2: 1, 3: 2},
            [_persist_atom(1, 256), _persist_atom(2, 257)],
            (_persist_atom(3, 512),),
        ),
        "deck.ppt",
    )

    assert content.count("N") == 500
