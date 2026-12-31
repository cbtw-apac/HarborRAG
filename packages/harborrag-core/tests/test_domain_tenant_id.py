"""A tenant ID holds no whitespace and no invisible or control character."""

from __future__ import annotations

import pytest

from harborrag_core.domain.project import Project
from harborrag_core.domain.validation import (
    MAX_TENANT_ID_LENGTH,
    TENANT_ID_CHARACTER_MESSAGE,
    has_invisible_character,
    require_tenant_id,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

REFUSED_CHARACTERS = pytest.mark.parametrize(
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
        " acme",
        "acme ",
        "ac me",
        "   ",
        "acme\t",
        "acme\n",
        "acme\u00a0",
        "\u3000acme",
        "ac\u2009me",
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
        "leading-space",
        "trailing-space",
        "inner-space",
        "blank",
        "trailing-tab",
        "trailing-newline",
        "no-break-space",
        "ideographic-space",
        "inner-thin-space",
    ],
)


@REFUSED_CHARACTERS
def test_require_tenant_id_refuses_whitespace_and_invisible_characters(tenant_id: str) -> None:
    """Every refused character gets the one text, wherever it stands in the ID.

    Kills: a tenant rule that refuses ASCII whitespace or control characters only; a padded
    ID stripped or accepted. A format character such as a zero-width space, a byte order
    mark or a soft hyphen, and a space at either end, make a second tenant that prints like
    the first; a lone surrogate cannot be stored.
    """
    with pytest.raises(ValueError) as raised:
        require_tenant_id(tenant_id)

    assert str(raised.value) == TENANT_ID_CHARACTER_MESSAGE


@REFUSED_CHARACTERS
def test_a_domain_record_refuses_a_tenant_with_a_refused_character(tenant_id: str) -> None:
    """Kills: a domain record that checks its tenant with the plain ID rule instead."""
    with pytest.raises(ValueError) as raised:
        Project(id="project-1", tenant_id=tenant_id, name="Project", collection="collection")

    assert str(raised.value) == TENANT_ID_CHARACTER_MESSAGE
    assert "acme" not in str(raised.value)


@pytest.mark.parametrize("refused", [" ", "\x00"], ids=["space", "nul"])
def test_characters_are_checked_before_the_length(refused: str) -> None:
    """Kills: the length checked first, which answers a padded or NUL ID with the length text."""
    with pytest.raises(ValueError) as raised:
        require_tenant_id("t" * MAX_TENANT_ID_LENGTH + refused)

    assert str(raised.value) == TENANT_ID_CHARACTER_MESSAGE


def test_an_empty_tenant_id_has_a_text_of_its_own() -> None:
    """Kills: an empty ID accepted, since it holds no refused character."""
    with pytest.raises(ValueError) as raised:
        require_tenant_id("")

    assert str(raised.value) == "tenant_id must not be empty"


@pytest.mark.parametrize(
    "tenant_id", ["acme", "CANARY-TENANT-A", "tenant_b.1", "Z\u00fcrich", "\u6771\u4eac"]
)
def test_require_tenant_id_accepts_printable_tenants(tenant_id: str) -> None:
    """Kills: a rule that refuses any non-ASCII letter, which prints as itself."""
    require_tenant_id(tenant_id)

    assert not has_invisible_character(tenant_id)
