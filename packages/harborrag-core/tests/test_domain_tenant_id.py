"""A tenant ID holds no whitespace and no invisible or control character."""

from __future__ import annotations

import pytest

from harborrag_core.domain.project import Project
from harborrag_core.domain.validation import (
    TENANT_ID_CHARACTER_MESSAGE,
    has_invisible_character,
    require_tenant_id,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

INVISIBLE_CHARACTERS = pytest.mark.parametrize(
    "tenant_id",
    [
        "acme\x00",
        "\x00",
        "ac\x07me",
        "acme\x1b",
        "acme\x7f",
        "acme\x9f",
        "acme\u200b",
        "\ufeffacme",
        "ac\u00adme",
        "acme\u2028",
        "acme\u2029",
        "acme\ud800",
    ],
    ids=[
        "trailing-nul",
        "nul-only",
        "bell",
        "escape",
        "delete",
        "c1-control",
        "zero-width-space",
        "byte-order-mark",
        "soft-hyphen",
        "line-separator",
        "paragraph-separator",
        "lone-surrogate",
    ],
)


@INVISIBLE_CHARACTERS
def test_require_tenant_id_refuses_an_invisible_character(tenant_id: str) -> None:
    """Kills a tenant rule that refuses whitespace or control characters only.

    A format character such as a zero-width space, a byte order mark or a soft hyphen
    makes a second tenant that prints like the first; a lone surrogate cannot be stored.
    """
    with pytest.raises(ValueError, match="control character"):
        require_tenant_id(tenant_id)


@INVISIBLE_CHARACTERS
def test_a_domain_record_refuses_a_tenant_with_an_invisible_character(tenant_id: str) -> None:
    """Kills a domain record that checks its tenant with the plain ID rule instead."""
    with pytest.raises(ValueError, match="control character") as raised:
        Project(id="project-1", tenant_id=tenant_id, name="Project", collection="collection")

    assert "acme" not in str(raised.value)


def test_the_invisible_character_refusal_has_one_text() -> None:
    """Kills a core text that drifts from the one HTTP and MCP answer with.

    An invisible character takes precedence over the ordinary whitespace check.
    """
    with pytest.raises(ValueError) as raised:
        require_tenant_id("acme\u200b")

    assert str(raised.value) == TENANT_ID_CHARACTER_MESSAGE


@pytest.mark.parametrize("tenant_id", ["acme", "CANARY-TENANT-A", "tenant_b.1", "Zürich", "東京"])
def test_require_tenant_id_accepts_printable_tenants(tenant_id: str) -> None:
    """Kills a rule that refuses any non-ASCII letter, which prints as itself."""
    require_tenant_id(tenant_id)

    assert not has_invisible_character(tenant_id)
