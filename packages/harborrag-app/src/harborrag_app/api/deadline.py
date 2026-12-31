"""The server-owned deadline every ``/v1`` handler runs under."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Request

from harborrag_core.contracts.errors import HarborDeadlineExceeded

from .settings import ApiSettings


@asynccontextmanager
async def server_deadline(seconds: float) -> AsyncIterator[None]:
    """Cancel the block once it outlives ``seconds``, and report that as the deadline.

    A ``TimeoutError`` that the block raises before then is a dependency's own, such as a
    database that never answers, and passes unchanged.

    Args:
        seconds: Longest time the block may run.

    Yields:
        None: Control to the block that the deadline bounds.

    Raises:
        HarborDeadlineExceeded: The block ran past the deadline.
    """
    deadline = asyncio.timeout(seconds)
    try:
        async with deadline:
            yield
    except TimeoutError as exc:
        if not deadline.expired():
            raise
        raise HarborDeadlineExceeded("API request exceeded its server deadline") from exc


async def enforce_deadline(request: Request) -> AsyncIterator[None]:
    """Cancel the handler once it outlives ``api_request_timeout_seconds``.

    Declared with ``scope="function"`` so the deadline ends when the handler returns; a
    streamed body keeps its own, longer deadline.

    Args:
        request: The request being served.

    Yields:
        None: Control to the handler.

    Raises:
        HarborDeadlineExceeded: The handler ran past the deadline.
    """
    settings: ApiSettings = request.app.state.settings
    async with server_deadline(settings.api_request_timeout_seconds):
        yield
