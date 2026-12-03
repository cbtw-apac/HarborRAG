"""Which tenants read the shared corpus: one named tenant, or every tenant with ``*``."""

from __future__ import annotations

import pytest

from harborrag_core.security import ALL_TENANTS, corpus_mode_for_tenant


@pytest.mark.parametrize(
    ("mode", "shared", "tenant", "expected"),
    [
        ("tenant_shared", "DEFAULT", "DEFAULT", "tenant_shared"),
        ("tenant_shared", "DEFAULT", "finance", "source_acl"),
        ("tenant_shared", ALL_TENANTS, "DEFAULT", "tenant_shared"),
        ("tenant_shared", ALL_TENANTS, "finance", "tenant_shared"),
        ("tenant_shared", None, "DEFAULT", "source_acl"),
        ("source_acl", "DEFAULT", "DEFAULT", "source_acl"),
        ("source_acl", ALL_TENANTS, "finance", "source_acl"),
        # A missing tenant never matches, not even the wildcard.
        ("tenant_shared", ALL_TENANTS, None, "source_acl"),
        ("tenant_shared", ALL_TENANTS, "", "source_acl"),
    ],
)
def test_corpus_mode_for_tenant(
    mode: str, shared: str | None, tenant: str | None, expected: str
) -> None:
    assert corpus_mode_for_tenant(mode, shared, tenant) == expected  # type: ignore[arg-type]


def test_the_wildcard_cannot_name_a_tenant_that_holds_data() -> None:
    from harborrag_core.storage.namespace import tenant_namespace

    with pytest.raises(ValueError):
        tenant_namespace(ALL_TENANTS)
