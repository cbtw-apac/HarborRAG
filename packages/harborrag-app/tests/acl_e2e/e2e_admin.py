"""Restore temporary ACL resources through the same admin API the demo uses.

A committed POST can lose its reply. Register cleanup first and identify new records
by the run's name or exact grant or membership, preserving every pre-existing ID.
"""

from __future__ import annotations

import re
from contextlib import AsyncExitStack

import httpx
from e2e_target import list_items

ADMIN = "/v1/admin"
ID_SHAPES = {
    "user_id": re.compile(r"usr_[0-9a-f]{32}"),
    "group_id": re.compile(r"grp_[0-9a-f]{32}"),
    "grant_id": re.compile(r"gnt_[0-9a-f]{32}"),
    "key_id": re.compile(r"[0-9a-f]{24}"),
}


async def remove(admin: httpx.AsyncClient, path: str) -> None:
    """Delete a known resource and require a 204 response."""
    response = await admin.delete(path)
    assert response.status_code == httpx.codes.NO_CONTENT, (
        path.split("/")[3],
        response.status_code,
    )


async def track_creation(
    undo: AsyncExitStack,
    admin: httpx.AsyncClient,
    collection: str,
    id_field: str,
    **identity: str | None,
) -> None:
    """Arrange to remove only new matching records, even if the POST returns no ID.

    The list endpoints include revoked keys. Revoke a new key again on every exit
    because a successful DELETE response alone does not prove revocation persisted.
    """

    async def matching_ids() -> set[str]:
        """Return the IDs of the listed rows whose fields equal ``identity``."""
        rows = await list_items(admin, collection)
        return {
            row[id_field]
            for row in rows
            if all(row[name] == value for name, value in identity.items())
        }

    before = await matching_ids()

    async def restore() -> None:
        """Delete each matching row made since ``before``.

        Each ID need only be one safe path segment: a changed ID format can itself be
        why the creation test failed.
        """
        for item_id in await matching_ids() - before:
            assert re.fullmatch(r"[a-zA-Z0-9_-]+", item_id), id_field
            await remove(admin, f"{ADMIN}/{collection}/{item_id}")

    undo.push_async_callback(restore)


async def issue_temporary_key(
    undo: AsyncExitStack, admin: httpx.AsyncClient, user_id: str, name: str
) -> dict[str, str]:
    """Issue a one-day key with compensation for failed, malformed or lost responses."""
    await track_creation(undo, admin, "keys", "key_id", owner_id=user_id, name=name)
    response = await admin.post(
        f"{ADMIN}/keys", json={"user_id": user_id, "name": name, "expires_in_days": 1}
    )
    return created(response, "key_id")


def created(response: httpx.Response, id_field: str) -> dict[str, str]:
    """Require 201 and a valid ID before using the result of a creation."""
    assert response.status_code == httpx.codes.CREATED, response.status_code
    body: dict[str, str] = response.json()
    assert ID_SHAPES[id_field].fullmatch(body[id_field]), id_field
    return body
