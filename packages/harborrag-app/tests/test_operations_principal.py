"""The operations' principal acts only in the tenants it names, and the CLI names one."""

from __future__ import annotations

import pytest

from harborrag_app.cli.local_mode import cli_principal, cli_scope
from harborrag_app.operations.principal import Principal
from harborrag_app.operations.scope import Scope
from harborrag_core.contracts.errors import HarborNotFoundError

pytestmark = [pytest.mark.unit, pytest.mark.acl]


def test_principal_never_reads_star_as_every_tenant() -> None:
    """``*`` is not a tenant, so it reaches none of them.

    Mutant killed: ``"*" in self.tenant_ids`` kept in ``can_access_tenant``.
    """
    principal = Principal(subject="cli:alex", role="owner", tenant_ids=frozenset({"*"}))

    assert principal.can_access_tenant("acme") is False


def test_principal_acts_only_in_the_tenants_it_names() -> None:
    """Mutant killed: ``can_access_tenant`` answering true for any tenant."""
    principal = Principal(subject="svc", role="reader", tenant_ids=frozenset({"acme"}))

    assert (principal.can_access_tenant("acme"), principal.can_access_tenant("globex")) == (
        True,
        False,
    )


def test_a_principal_that_names_no_tenant_acts_in_none() -> None:
    """An empty tenant set is no tenant, not every tenant, and ``require`` refuses it.

    Mutant killed: an empty ``tenant_ids`` read as unrestricted in ``can_access_tenant``, the
    way ``tenant_ids=None`` reads on the control-plane ports.
    """
    principal = Principal(subject="svc", role="owner", tenant_ids=frozenset())

    assert principal.can_access_tenant("acme") is False
    with pytest.raises(HarborNotFoundError, match="^not found$"):
        Scope(principal, "acme").require("reader")


def test_cli_principal_holds_only_the_chosen_tenant() -> None:
    """The local operator owns the tenant the command acts in and no other.

    Mutant killed: ``cli_principal`` still built on ``{"*"}``, or on a tenant other than the
    one ``cli_scope`` acts in.
    """
    scope = cli_scope("acme")

    assert scope.principal.tenant_ids == {"acme"}
    assert scope.principal.role == "owner"
    assert cli_principal("globex").tenant_ids == {"globex"}


def test_cli_scope_cannot_act_in_another_tenant() -> None:
    """The local operator chosen for one tenant gets not found in another.

    Mutant killed: the CLI principal kept on ``*`` while ``can_access_tenant`` still reads
    it, which lets a scope moved to another tenant pass ``require``.
    """
    scope = cli_scope("acme")
    moved = Scope(scope.principal, "globex", access=scope.access)

    scope.require("owner")
    with pytest.raises(HarborNotFoundError, match="^not found$"):
        moved.require("reader")
