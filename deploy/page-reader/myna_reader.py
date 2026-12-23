"""The page reader: a small web service that turns PDFs and images into Markdown.

It runs Myna-OCR on the CPU. Files stay in the process that reads them and are
deleted right after; logs hold sizes and times, never text.
ONNX Runtime, which runs the models, reports its use to Microsoft unless told not to
before it loads, so ``main`` turns that off first.

    POST /read    the file's bytes in, {"reader": ..., "pages": [{"page": 1, "markdown": ...}]} out
    GET  /health  200 once every process has loaded the models

A file Myna cannot read gives 422 and one above the size limit 413. HarborRAG treats
both as a rejected file, and every 5xx answer as a reader that is down for now.

Typical usage example:

    uv run --no-project --with-requirements requirements.txt myna_reader.py
    curl --data-binary @report.pdf http://127.0.0.1:8080/read
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from typing import Any

MODEL_ID = "greasebird/myna-ocr"
MODEL_REVISION = "cb972d4a26b23913321752586b580e673c678feb"
"""The 1.0.0 models. A new package or model version needs a new reader name in parsers.yaml."""

MAX_FILE_BYTES = 128 * 1024 * 1024
"""HarborRAG's own limit for one file."""

_THREADS_PER_PROCESS = 1
"""Myna reads fewer pages a second with more threads; more processes read more files."""

_HEADING = re.compile(r"<h([1-6])>(.*?)</h\1>", re.DOTALL)
_LIST_ITEM = re.compile(r"<li>\s*(?:[•·▪●○■□◦]\s*)?(.*?)</li>", re.DOTALL)
_CODE = re.compile(r"<pre>(.*?)</pre>", re.DOTALL)
_PARAGRAPH = re.compile(r"<p>(.*?)</p>", re.DOTALL)
_TABLE = re.compile(r"(<table\b.*?</table>)", re.DOTALL)
_LIST_TAG = re.compile(r"</?ul>")
_BLANK_LINES = re.compile(r"\n{3,}")
_FORMULA = re.compile(r"(\$\$.+?\$\$|(?<![\w$])\$(?=\S)[^$\n]+?(?<=\S)\$(?![\w$]))", re.DOTALL)
_MARKUP = re.compile(r"[\\`*_~\[<&]|^(?=[#>|+-])", re.MULTILINE)
"""Characters that Markdown would read as markup, in text the file really holds."""

logger = logging.getLogger("harborrag.page_reader")

_converter: Any = None
"""The Myna converter of this process. PDFium reads one file at a time per process."""


def to_markdown(page_html: str) -> str:
    """Turn one page of Myna's HTML into Markdown. Tables stay HTML."""
    parts = []
    for piece in _TABLE.split(page_html):
        if piece.startswith("<table"):
            parts.append(f"\n{piece}\n")
            continue
        text = _LIST_TAG.sub("", piece)
        text = _HEADING.sub(lambda m: f"\n{'#' * int(m[1])} {_as_text(m[2])}\n", text)
        text = _LIST_ITEM.sub(lambda m: f"- {_as_text(m[1])}", text)
        text = _CODE.sub(lambda m: f"\n```\n{html.unescape(m[1])}\n```\n", text)
        parts.append(_PARAGRAPH.sub(lambda m: f"\n{_as_text(m[1])}\n", text))
    return _BLANK_LINES.sub("\n\n", "\n".join(parts)).strip()


def _as_text(escaped_html: str) -> str:
    """Write HTML text as Markdown that reads back the same. Formulas stay LaTeX."""
    pieces = _FORMULA.split(html.unescape(escaped_html))
    pieces[::2] = [_MARKUP.sub(lambda m: f"\\{m[0]}", piece) for piece in pieces[::2]]
    return "".join(pieces)


def prepare() -> str:
    """Download the pinned models and compile Myna's C helpers, once.

    Returns:
        The folder that holds the models.
    """
    import myna_ocr
    from huggingface_hub import snapshot_download

    native = Path(myna_ocr.__file__).parent / "native"
    if not list(native.glob("*.so")):
        if shutil.which("gcc") is None:
            logger.warning("gcc is missing; Myna runs its slower Python code")
        else:
            subprocess.run(
                ["bash", str(native / "build.sh")],
                check=True,
                env={**os.environ, "PYTHON": sys.executable},
                stdout=subprocess.DEVNULL,
            )
    return snapshot_download(
        MODEL_ID, revision=MODEL_REVISION, ignore_patterns=["assets/*", "*.md"]
    )


def load(models: str) -> None:
    """Load the models into this process."""
    global _converter
    from myna_ocr import Converter

    _converter = Converter(models, threads=_THREADS_PER_PROCESS)
    if _converter.structure is None or _converter.math is None:
        raise RuntimeError("Myna's layout or math model did not load")


def kept_blocks(blocks: list[Any], *, first_page: bool) -> list[Any]:
    """Drop a page's header, footer and page number, except on the first page.

    They repeat on every page, but a resume may name its owner only there.
    """
    return [block for block in blocks if first_page or block.label != "page_furniture"]


def read_file(data: bytes) -> list[dict[str, object]]:
    """Read one file in this process.

    Args:
        data: The PDF or image.

    Returns:
        The number and Markdown of every page.

    Raises:
        ValueError: The file is neither a PDF nor an image Myna can read.
    """
    from myna_ocr.render import page_html

    with tempfile.NamedTemporaryFile() as file:
        file.write(data)
        file.flush()
        pages: list[dict[str, object]] = []
        try:
            for index, page in _converter.convert(file.name):
                page.blocks = kept_blocks(page.blocks, first_page=index == 0)
                pages.append({"page": index + 1, "markdown": to_markdown(page_html(page))})
        except Exception as error:
            raise ValueError(type(error).__name__) from None
        return pages


class Reader:
    """Processes that each read one file at a time.

    Args:
        processes: How many files to read at once.
        models: Folder that holds the models.
    """

    def __init__(self, processes: int, models: str) -> None:
        self.name = f"myna-ocr-{version('myna-ocr')}"
        self._pool = ProcessPoolExecutor(
            processes,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=load,
            initargs=(models,),
        )
        for ready in [self._pool.submit(time.sleep, 1) for _ in range(processes)]:
            ready.result()

    def read(self, data: bytes) -> dict[str, object]:
        """Read a file in the next free process and wait for it."""
        return {"reader": self.name, "pages": self._pool.submit(read_file, data).result()}


class Handler(BaseHTTPRequestHandler):
    """Answers ``POST /read`` and ``GET /health``."""

    reader: Reader
    timeout = 60

    def do_GET(self) -> None:
        """Say that the reader is up."""
        if self.path == "/health":
            self._answer(HTTPStatus.OK, {"reader": self.reader.name})
        else:
            self._answer(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        """Read the file in the request body."""
        size = self.headers.get("Content-Length", "")
        if self.path != "/read":
            self._answer(HTTPStatus.NOT_FOUND, {"error": "not found"})
        elif not size.isdecimal():
            self._answer(HTTPStatus.LENGTH_REQUIRED, {"error": "Content-Length is missing"})
        elif int(size) > MAX_FILE_BYTES:
            self._answer(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "the file is too large"})
        else:
            self._read(self.rfile.read(int(size)))

    def _read(self, data: bytes) -> None:
        """Answer with the file's pages, or with why there are none."""
        started = time.monotonic()
        try:
            answer = self.reader.read(data)
        except ValueError as error:
            logger.warning("refused bytes=%d error=%s", len(data), error)
            self._answer(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "the file cannot be read"})
        except BrokenProcessPool:
            logger.exception("a reading process died bytes=%d; stopping", len(data))
            self._answer(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "the reader is restarting"})
            self.server.shutdown()
        else:
            seconds = time.monotonic() - started
            pages = len(answer["pages"])
            logger.info("read bytes=%d pages=%d seconds=%.1f", len(data), pages, seconds)
            self._answer(HTTPStatus.OK, answer)

    def _answer(self, status: HTTPStatus, body: dict[str, object]) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the health checks out of the log."""


def main() -> int:
    """Start the service.

    Returns:
        The exit code: 1 when a reading process died, so the container restarts.
    """
    parser = argparse.ArgumentParser(description="Turn PDFs and images into Markdown over HTTP.")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--processes", type=int, default=2, help="files to read at once")
    parser.add_argument("--prepare", action="store_true", help="download the models and stop")
    arguments = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.environ["ORT_DISABLE_TELEMETRY"] = "1"
    models = prepare()
    if arguments.prepare:
        return 0
    Handler.reader = Reader(arguments.processes, models)
    server = ThreadingHTTPServer((arguments.host, arguments.port), Handler)
    logger.info("%s listens on %s:%d", Handler.reader.name, arguments.host, arguments.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
