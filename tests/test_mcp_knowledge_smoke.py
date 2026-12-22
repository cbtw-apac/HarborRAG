"""The MCP smoke script's compact output names the caller by IDs and counts only."""

from __future__ import annotations

import pytest
from scripts import mcp_knowledge_smoke

pytestmark = pytest.mark.unit

TENANT = "CANARY-TENANT-A"
KEY_ID = "key_0123456789abcdef0123456789abcdef"
USER_ID = "usr_0123456789abcdef0123456789abcdef"


def _whoami_answer() -> dict[str, object]:
    """Return a ``whoami`` answer of a person with two groups and one grant."""
    return {
        "principal_id": f"user:{USER_ID}",
        "caller_kind": "user",
        "user_id": USER_ID,
        "key_id": KEY_ID,
        "tenant_id": TENANT,
        "group_ids": [
            "grp_0000000000000000000000000000000a",
            "grp_0000000000000000000000000000000b",
        ],
        "grants": [{"grant_id": "gnt_0000000000000000000000000000000c", "role": "reader"}],
        "role": "reader",
        "legacy_owner": None,
    }


def test_compact_whoami_shows_the_tenant_and_counts_without_the_key_or_person() -> None:
    """The compact ``whoami`` line has the tenant, the caller kind and two counts.

    Kills: a compact line that prints ``{}`` for the caller, so a key of the wrong tenant
    looks the same as the right one, and one that prints the key, the person or the grants.
    """
    compact = mcp_knowledge_smoke._compact({"caller": _whoami_answer()})

    assert compact == {
        "caller": {
            "tenant_id": TENANT,
            "caller_kind": "user",
            "group_ids_count": 2,
            "grants_count": 1,
        }
    }
