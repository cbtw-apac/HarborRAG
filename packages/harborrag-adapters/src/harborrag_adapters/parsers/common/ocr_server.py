"""Reads PDFs and images with a page reader, a service that answers in Markdown.

The file goes to the configured URL and nowhere else: a proxy named in the
environment and a redirect are both ignored. Nothing reads the file in the
service's place, so a reader that is down raises an error the run retries.

Typical usage example:

    options = OcrServerConfig(url="http://page-reader:8080/read", reader="myna-ocr-1.0.0")
    reading = OcrServerEngine(options).read(pdf_bytes)
"""

from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from typing import ClassVar
from urllib.parse import urlsplit

import requests
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from harborrag_adapters.parsers.common.markdown import elements_text, markdown_elements
from harborrag_adapters.parsers.common.option_rules import (
    TEXT,
    OptionRule,
    concealed,
    or_null,
    require_permitted_options,
)
from harborrag_adapters.parsers.common.pages import HarborPageEngine, PageReading
from harborrag_adapters.parsers.errors import (
    PageReaderDownError,
    ParseError,
    ParserUnavailableError,
)

_CONNECT_TIMEOUT_SECONDS = 10
_READ_TIMEOUT_SECONDS = 25 * 60
"""Below the 30 minutes a parse may take, so a slow reader fails here and is retried."""

_NO_PROXY: dict[str, str | None] = {"http": None, "https": None, "all": None}
_FILE_REFUSED = frozenset(
    {
        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
        HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
        HTTPStatus.UNPROCESSABLE_ENTITY,
    }
)
_TRY_AGAIN = frozenset(
    {HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_EARLY, HTTPStatus.TOO_MANY_REQUESTS}
)


def _is_http_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parts = urlsplit(value)
        return parts.scheme in {"http", "https"} and bool(parts.hostname) and parts.port != 0
    except ValueError:
        return False


_OPTION_RULES = {
    "url": concealed(or_null(OptionRule("an http:// or https:// address", _is_http_url))),
    "reader": or_null(TEXT),
}


@dataclass(slots=True)
class OcrServerConfig:
    """Where the page reader is, and which one it must be.

    Attributes:
        url: Address files are sent to. Blank or None means no reader is set up.
        reader: Name and version the service must report, such as ``myna-ocr-1.0.0``.
            Required with a URL, because another version reads files differently.
    """

    url: str | None = None
    reader: str | None = None

    def __post_init__(self) -> None:
        """Count blank text as None and check both values.

        Raises:
            ValueError: The URL is no HTTP address, or a URL has no reader.
        """
        for name in _OPTION_RULES:
            written = getattr(self, name)
            if isinstance(written, str):
                setattr(self, name, written.strip() or None)
        require_permitted_options(
            "ocr-server", {"url": self.url, "reader": self.reader}, _OPTION_RULES
        )
        if self.url and not self.reader:
            raise ValueError("ocr-server reader must name the page reader and its version")


class _Page(BaseModel):
    """One page of the answer."""

    model_config = ConfigDict(hide_input_in_errors=True)

    page: int = Field(ge=1)
    markdown: str


class _Answer(BaseModel):
    """What the service returns for one file."""

    model_config = ConfigDict(hide_input_in_errors=True)

    reader: str
    pages: list[_Page]


class OcrServerEngine(HarborPageEngine):
    """Send a file to a page reader and split its Markdown into elements.

    Args:
        options: The reader to use. Without one, every read says it is not set up.

    Attributes:
        name: Engine name.
        options: The reader to use.
    """

    name: ClassVar[str] = "ocr-server"

    def __init__(self, options: OcrServerConfig | None = None) -> None:
        self.options = options or OcrServerConfig()

    def read(self, data: bytes) -> PageReading:
        """Read one file with the service.

        Args:
            data: The PDF or image.

        Returns:
            The elements of every page, each with its page number.

        Raises:
            ParseError: The service refuses the file.
            PageReaderDownError: The service does not answer, or answers that it is busy.
            ParserUnavailableError: No service is set up, or the URL leads to something else.
        """
        answer = self._answer(self._post(data))
        elements = [
            element
            for page in answer.pages
            for element in markdown_elements(
                page.markdown,
                source_id=f"page:{page.page}",
                metadata={"page": page.page, "engine": self.name},
            )
        ]
        return PageReading(
            content=elements_text(elements),
            elements=elements,
            metadata={"page_count": len(answer.pages), "page_reader": answer.reader},
        )

    def _post(self, data: bytes) -> bytes:
        """Send the file and return the body of a successful answer."""
        if self.options.url is None:
            raise ParserUnavailableError(
                "No page reader is set up for PDFs and images; "
                "set the url of the ocr-server engine in parsers.yaml"
            )
        try:
            response = requests.post(
                self.options.url,
                data=data,
                headers={"Content-Type": "application/octet-stream"},
                timeout=(_CONNECT_TIMEOUT_SECONDS, _READ_TIMEOUT_SECONDS),
                allow_redirects=False,
                proxies=_NO_PROXY,  # type: ignore[arg-type]  # requests drops a scheme set to None
            )
        except requests.RequestException as error:
            raise PageReaderDownError(
                f"The page reader did not answer: {type(error).__name__}"
            ) from error
        status = response.status_code
        if status == HTTPStatus.OK:
            return response.content
        if status in _FILE_REFUSED:
            raise ParseError(f"The page reader refused the file: HTTP {status}")
        if status in _TRY_AGAIN or status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            raise PageReaderDownError(f"The page reader could not read the file now: HTTP {status}")
        raise ParserUnavailableError(
            f"The ocr-server url does not lead to a page reader: HTTP {status}"
        )

    def _answer(self, body: bytes) -> _Answer:
        """Check the answer's shape and that the expected reader gave it."""
        try:
            answer = _Answer.model_validate_json(body)
        except ValidationError as error:
            raise ParserUnavailableError(
                "The ocr-server url does not lead to a page reader: its answer has another format"
            ) from error
        if answer.reader != self.options.reader:
            raise ParserUnavailableError(
                f"The page reader is {answer.reader!r}, "
                f"but parsers.yaml names {self.options.reader!r}"
            )
        return answer
