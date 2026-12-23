"""The client of the page reader, against a small HTTP server that plays its part."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from harborrag_adapters.parsers import (
    OcrServerConfig,
    OcrServerEngine,
    PageReaderDownError,
    ParserUnavailableError,
)
from harborrag_adapters.parsers.errors import ParseError

pytestmark = pytest.mark.unit

READER = "myna-ocr-1.0.0"
SECRET_TEXT = "Alex Example, alex@example.com"
ANSWER = {
    "reader": READER,
    "pages": [
        {"page": 1, "markdown": "# Runbook\n\nDrain the queue."},
        {"page": 2, "markdown": ""},
        {"page": 3, "markdown": "| Step | Owner |\n|---|---|\n| Drain | Ops |"},
    ],
}


class _FakeReader(ThreadingHTTPServer):
    """Answers every file with ``status`` and ``body``, and keeps what it was sent."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.status = 200
        self.body: object = ANSWER
        self.location: str | None = None
        self.received: list[tuple[str, bytes]] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/read"


class _Handler(BaseHTTPRequestHandler):
    server: _FakeReader

    def do_POST(self) -> None:
        data = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.received.append((self.path, data))
        body = self.server.body
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(self.server.status)
        if self.server.location:
            self.send_header("Location", self.server.location)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def reader() -> Iterator[_FakeReader]:
    server = _FakeReader()
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


def _engine(url: str) -> OcrServerEngine:
    return OcrServerEngine(OcrServerConfig(url=url, reader=READER))


def test_read_sends_the_file_and_returns_every_page_as_elements(reader: _FakeReader) -> None:
    reading = _engine(reader.url).read(b"%PDF-1.7 example")

    assert reader.received == [("/read", b"%PDF-1.7 example")]
    assert [(item.id, item.type, item.content) for item in reading.elements] == [
        ("page:1:0", "heading", "Runbook"),
        ("page:1:1", "paragraph", "Drain the queue."),
        ("page:3:0", "table", "Step\tOwner\nDrain\tOps"),
    ]
    assert [item.metadata["page"] for item in reading.elements] == [1, 1, 3]
    assert reading.content == (
        "# Runbook\n\nDrain the queue.\n\n| Step | Owner |\n| --- | --- |\n| Drain | Ops |"
    )
    assert reading.metadata == {"page_count": 3, "page_reader": READER}


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (413, ParseError),
        (415, ParseError),
        (422, ParseError),
        (408, PageReaderDownError),
        (429, PageReaderDownError),
        (500, PageReaderDownError),
        (503, PageReaderDownError),
        (400, ParserUnavailableError),
        (401, ParserUnavailableError),
        (404, ParserUnavailableError),
    ],
)
def test_a_failed_answer_says_whether_to_reject_the_file_or_read_it_again(
    reader: _FakeReader, status: int, error: type[Exception]
) -> None:
    reader.status, reader.body = status, {"error": SECRET_TEXT}

    with pytest.raises(error, match=f"HTTP {status}") as raised:
        _engine(reader.url).read(b"data")

    assert SECRET_TEXT not in str(raised.value)


def test_a_reader_that_does_not_answer_is_down(reader: _FakeReader) -> None:
    url = reader.url.replace("http://", "http://user:hidden-password@")
    reader.shutdown()
    reader.server_close()

    with pytest.raises(PageReaderDownError, match="ConnectionError") as raised:
        _engine(url).read(b"data")

    assert "hidden-password" not in f"{raised.value} {raised.value.__cause__}"


def test_the_file_never_follows_a_redirect_or_a_proxy(
    reader: _FakeReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    reader.status, reader.location = 307, reader.url.replace("/read", "/elsewhere")

    with pytest.raises(ParserUnavailableError, match="HTTP 307"):
        _engine(reader.url).read(b"data")

    assert [path for path, _ in reader.received] == ["/read"]


@pytest.mark.parametrize(
    "body",
    [
        b"<html>Sign in</html>",
        {"reader": READER},
        {"reader": READER, "pages": [{"page": 0, "markdown": SECRET_TEXT}]},
        {"reader": READER, "pages": [{"page": 1, "text": SECRET_TEXT}]},
    ],
)
def test_an_answer_in_another_format_is_a_wrong_url(reader: _FakeReader, body: object) -> None:
    reader.body = body

    with pytest.raises(ParserUnavailableError, match="another format") as raised:
        _engine(reader.url).read(b"data")

    assert SECRET_TEXT not in f"{raised.value} {raised.value.__cause__}"


def test_another_reader_version_is_refused(reader: _FakeReader) -> None:
    reader.body = {**ANSWER, "reader": "myna-ocr-2.0.0"}

    with pytest.raises(ParserUnavailableError, match=r"myna-ocr-2\.0\.0.*myna-ocr-1\.0\.0"):
        _engine(reader.url).read(b"data")


@pytest.mark.parametrize("url", [None, "", "  "])
def test_without_a_url_reading_says_no_reader_is_set_up(url: str | None) -> None:
    engine = OcrServerEngine(OcrServerConfig(url=url, reader=READER))

    with pytest.raises(ParserUnavailableError, match="No page reader is set up"):
        engine.read(b"data")


@pytest.mark.parametrize(
    "url", ["page-reader:8080/read", "ftp://hidden-host/read", "http://", "http://host:99999/", 8]
)
def test_a_url_that_is_no_http_address_is_refused_without_showing_it(url: object) -> None:
    with pytest.raises(ValueError, match="url must be an http:// or https:// address") as raised:
        OcrServerConfig(url=url, reader=READER)  # type: ignore[arg-type]  # YAML can hold any type

    assert "hidden-host" not in str(raised.value)


def test_a_url_needs_the_readers_name_and_version() -> None:
    with pytest.raises(ValueError, match="reader must name the page reader and its version"):
        OcrServerConfig(url="https://reader.example.com/read")
