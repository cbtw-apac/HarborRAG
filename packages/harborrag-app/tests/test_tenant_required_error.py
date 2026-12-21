"""TenantRequiredError moved to core; the app module re-exports it."""

from __future__ import annotations

import pytest

from harborrag_app.operations.errors import TenantRequiredError as AppTenantRequiredError
from harborrag_core.contracts.errors import TenantRequiredError

pytestmark = [pytest.mark.unit, pytest.mark.acl]


def test_tenant_required_error_is_one_class_in_core_and_app() -> None:
    """The app's tenant-required error is the very class defined in core."""
    assert AppTenantRequiredError is TenantRequiredError
