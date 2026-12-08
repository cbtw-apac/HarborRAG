"""Server-Sent Events event framing shared by the HTTP routes and the in-process chat stream."""

from __future__ import annotations

import json


def sse_frame(name: str, payload: object, *, event_id: int | None = None) -> bytes:
    r"""Encode one ``id: <n>\nevent: <name>\ndata: <json>\n\n`` frame.

    ``event_id`` is omitted when the caller has no stable sequence to give it.
    """
    id_line = f"id: {event_id}\n" if event_id is not None else ""
    return f"{id_line}event: {name}\ndata: {json.dumps(payload)}\n\n".encode()
