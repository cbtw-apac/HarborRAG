"""Retarget the configured PDF OCR server at a URL this machine can reach.

`HARBORRAG_OCR_SERVER_URL` is usually written for the containerized ingestion worker
and names a Docker DNS alias, which only resolves inside `harborrag-data-network`.
These smoke scripts run on the host, where that name does not resolve and LiteParse
fails every scanned page with `OCR failed: ... error sending request`.

So the configured hostname is swapped for the loopback interface (keeping the
scheme, port, and path) whenever this machine cannot resolve it, which leaves a
run inside the container untouched. Set `HARBOR_SMOKE_OCR_SERVER_URL` to point
at a different OCR server instead, or `HARBORRAG_OCR_SERVER_URL` to move the
server for every process that loads the catalog.
"""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, urlsplit, urlunsplit

from .environment import env

if TYPE_CHECKING:
    from harborrag_adapters.parsers import HarborParserRegistry

OCR_SERVER_URL_VARIABLE = "HARBOR_SMOKE_OCR_SERVER_URL"
LOOPBACK_HOST = "localhost"


def _resolvable(hostname: str) -> bool:
    """Report whether this machine can resolve `hostname` to an address."""
    try:
        socket.getaddrinfo(hostname, None)
    except OSError:
        return False
    return True


def _loopback_netloc(parsed: SplitResult) -> str:
    """Rebuild one URL's authority against the loopback host.

    Userinfo and the port are preserved: only the hostname is container-local,
    and an OCR server published on the host keeps the same port number.
    """
    credentials = ""
    if parsed.username:
        credentials = parsed.username
        if parsed.password:
            credentials += f":{parsed.password}"
        credentials += "@"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{credentials}{LOOPBACK_HOST}{port}"


def host_ocr_server_url(configured: str | None) -> str | None:
    """Return the OCR server URL to use from the machine running the smoke check.

    An explicit `HARBOR_SMOKE_OCR_SERVER_URL` always wins. Otherwise the
    configured URL is returned unchanged unless its hostname is unresolvable
    here, in which case only the host is replaced with the loopback interface.
    """
    override = env(OCR_SERVER_URL_VARIABLE)
    if override:
        return override
    if not configured:
        return configured

    parsed = urlsplit(configured)
    hostname = parsed.hostname
    if not hostname or hostname == LOOPBACK_HOST or _resolvable(hostname):
        return configured
    return urlunsplit(parsed._replace(netloc=_loopback_netloc(parsed)))


def apply_host_ocr_server_url(harbor_parser: HarborParserRegistry) -> None:
    """Rewrite the PDF and image engines' OCR server URL for this host.

    A rewrite is announced, so a smoke run never silently parses against another
    OCR service than the configured one.
    """
    for family in ("pdf", "image"):
        options = harbor_parser.create(family).engine.options
        configured = options.ocr_server_url
        resolved = host_ocr_server_url(configured)
        if resolved == configured:
            continue
        options.ocr_server_url = resolved
        print(
            f"[parsers] {family} ocr_server_url={configured!r} is not reachable "
            f"from this host; using {resolved!r}"
        )
