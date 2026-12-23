"""The page reader service: its Markdown and its answers, without Myna's models."""

import importlib.util
import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures.process import BrokenProcessPool
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from harborrag_adapters.parsers.common.markdown import markdown_blocks

pytestmark = pytest.mark.unit

SERVICE = Path(__file__).resolve().parents[1] / "deploy/page-reader/myna_reader.py"
TEXT = "Alex Example, alex@example.com"
PAGES = [{"page": 1, "markdown": f"# CV\n\n{TEXT}"}]


def _service() -> ModuleType:
    spec = importlib.util.spec_from_file_location("myna_reader", SERVICE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeReader:
    """Returns one page, or raises ``error``."""

    name = "myna-ocr-1.0.0"
    error: Exception | None = None

    def read(self, data: bytes) -> dict[str, object]:
        if self.error is not None:
            raise self.error
        return {"reader": self.name, "pages": PAGES}


class _RunningService:
    """The service on a free port, with a fake in place of Myna."""

    def __init__(self) -> None:
        module = _service()
        self.reader = _FakeReader()
        module.Handler.reader = self.reader
        self.max_file_bytes: int = module.MAX_FILE_BYTES
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()

    def request(
        self, method: str, path: str, *, body: bytes = b"", size: str | None = None
    ) -> tuple[int, dict[str, object]]:
        connection = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        connection.putrequest(method, path)
        if size != "":
            connection.putheader("Content-Length", size or str(len(body)))
        connection.endheaders(body or None)
        response = connection.getresponse()
        answer = json.loads(response.read())
        connection.close()
        return response.status, answer


@pytest.fixture
def service() -> Iterator[_RunningService]:
    running = _RunningService()
    yield running
    running.server.shutdown()
    running.server.server_close()


def test_a_file_comes_back_as_pages_and_leaves_no_text_in_the_log(
    service: _RunningService, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO"):
        answer = service.request("POST", "/read", body=b"%PDF-1.7")

    assert answer == (200, {"reader": "myna-ocr-1.0.0", "pages": PAGES})
    assert "pages=1" in caplog.text
    assert TEXT not in caplog.text


def test_health_names_the_reader(service: _RunningService) -> None:
    assert service.request("GET", "/health") == (200, {"reader": "myna-ocr-1.0.0"})


def test_requests_the_service_cannot_take(service: _RunningService) -> None:
    too_large = str(service.max_file_bytes + 1)

    assert service.request("GET", "/other")[0] == 404
    assert service.request("POST", "/other", body=b"x")[0] == 404
    assert service.request("POST", "/read", size="")[0] == 411
    assert service.request("POST", "/read", size="-5")[0] == 411
    assert service.request("POST", "/read", size=too_large)[0] == 413


def test_a_file_myna_cannot_read_is_refused_and_the_service_goes_on(
    service: _RunningService,
) -> None:
    service.reader.error = ValueError("PdfiumError")

    assert service.request("POST", "/read", body=b"x")[0] == 422
    assert service.request("GET", "/health")[0] == 200


def test_a_reading_process_that_died_stops_the_service(service: _RunningService) -> None:
    service.reader.error = BrokenProcessPool("a child process terminated abruptly")

    assert service.request("POST", "/read", body=b"x")[0] == 503
    service.thread.join(timeout=10)
    assert not service.thread.is_alive()


@pytest.mark.parametrize(
    "text",
    [
        "a*b*c, _x_, __init__, `q`, [1](u) and ~~z~~",
        "# of users",
        "- a dash",
        "| a | b",
        r"x < y & z, \alpha",
        "$x_i * y$ costs $5 *net*",
        r"$$\frac{a}{b}$$",
    ],
)
def test_text_reads_back_as_the_file_has_it(text: str) -> None:
    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    markdown = _service().to_markdown(f"<p>{escaped}</p>")

    assert [(block.kind, block.content) for block in markdown_blocks(markdown)] == [
        ("paragraph", text)
    ]


def test_blocks_of_a_page_become_markdown() -> None:
    page = (
        "<h1>Runbook</h1>\n<ul>\n<li>• Drain</li>\n<li>Deploy</li>\n</ul>\n"
        "<table><tr><th>a*</th></tr></table>\n<pre>if a_b:\n  go()</pre>\n<p>Done &amp; dusted</p>"
    )

    markdown = _service().to_markdown(page)

    assert [(block.kind, block.content) for block in markdown_blocks(markdown)] == [
        ("heading", "Runbook"),
        ("list", "- Drain\n- Deploy"),
        ("table", "a*"),
        ("code", "if a_b:\n  go()"),
        ("paragraph", "Done & dusted"),
    ]


def test_only_the_first_page_keeps_its_header_and_footer() -> None:
    labels = ("page_furniture", "heading", "text", "page_furniture")
    first, second = (
        [SimpleNamespace(label=label) for label in labels],
        [SimpleNamespace(label=label) for label in labels],
    )
    kept = _service().kept_blocks

    assert kept(first, first_page=True) == first
    assert [block.label for block in kept(second, first_page=False)] == ["heading", "text"]


def test_onnx_runtime_loads_with_its_telemetry_off(tmp_path: Path) -> None:
    package = tmp_path / "myna_ocr"
    (package / "native").mkdir(parents=True)
    (package / "native" / "helpers.so").touch()
    (package / "__init__.py").write_text(
        "import os\nprint('telemetry off:', os.environ.get('ORT_DISABLE_TELEMETRY'))\n"
    )
    (tmp_path / "huggingface_hub.py").write_text("def snapshot_download(*a, **k): return ''\n")
    environment = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}

    result = subprocess.run(
        [sys.executable, str(SERVICE), "--prepare"],
        env={**environment, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )

    assert result.stdout == "telemetry off: 1\n"
