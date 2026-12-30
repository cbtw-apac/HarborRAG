"""``error_body`` and ``ConnectionRef`` behave the same under any transport."""

import pytest
from cli_fakes import raised_in_temporal_client

from harborrag_app.operations import ConnectionRef, Scope, error_body
from harborrag_app.operations.errors import INTERNAL_MESSAGE
from harborrag_app.operations.principal import Principal
from harborrag_core.contracts.errors import (
    HarborAlreadyRunningError,
    HarborAuthError,
    HarborCapabilityError,
    HarborConfigurationError,
    HarborNotFoundError,
    HarborPreconditionFailedError,
)
from harborrag_core.models.errors import HarborRerankAuthenticationError
from harborrag_runtime.config.connectors.models.spec import ConnectionValidationError, FieldIssue

pytestmark = pytest.mark.unit


CASES = [
    (HarborNotFoundError("x"), 404, "not_found"),
    (HarborAlreadyRunningError("busy"), 409, "already_running"),
    (HarborPreconditionFailedError("stale"), 412, "precondition_failed"),
    (HarborCapabilityError("nope"), 501, "not_supported"),
    (HarborConfigurationError("dsn=secret"), 500, "internal_error"),
    (ValueError("boom"), 500, "internal_error"),
]


@pytest.mark.parametrize(("exc", "status", "code"), CASES)
def test_error_body_maps_status_and_code(exc: BaseException, status: int, code: str) -> None:
    """Each error class keeps its status and catalogue code."""
    body = error_body(exc)

    assert (body.status, body.code) == (status, code)


def test_error_body_lists_failing_fields_of_a_connection() -> None:
    """A connection's field errors come back as ``[{field, issue}]``."""
    exc = ConnectionValidationError(
        [FieldIssue("config.source_path", "must be inside /data/sources")]
    )

    body = error_body(exc)

    assert (body.status, body.code) == (422, "validation_error")
    assert body.details == [
        {"field": "config.source_path", "issue": "must be inside /data/sources"}
    ]


def test_error_body_hides_configuration_text() -> None:
    """A configuration error's own text, which may hold a DSN, never reaches the client."""
    body = error_body(HarborConfigurationError("dsn=secret"))

    assert "secret" not in body.message
    assert body.details is None


def test_error_body_hides_a_model_providers_failure() -> None:
    """A model error's own text, which names the provider's answer, never reaches the client."""
    refusal = HarborRerankAuthenticationError(
        "AuthenticationError: provider request failed with status 401"
    )

    body = error_body(refusal)

    assert (body.status, body.code) == (500, "internal_error")
    assert body.message == INTERNAL_MESSAGE


def test_error_body_names_the_lost_dependency() -> None:
    """A lost Temporal connection is a 503 that names the dependency."""
    body = error_body(raised_in_temporal_client())

    assert (body.status, body.code) == (503, "dependency_unavailable")
    assert body.details == {"dependency": "temporal"}


def test_error_body_hides_unknown_failure_text() -> None:
    """An unexpected error's own text never reaches the client."""
    assert "boom" not in error_body(ValueError("boom")).message


def test_connection_ref_round_trips() -> None:
    """``project_id/connection_id`` parses and prints back unchanged."""
    ref = ConnectionRef.parse("default/harborrag-workspace")

    assert str(ref) == "default/harborrag-workspace"
    assert ref.key("DEMO").connection_id == "harborrag-workspace"


@pytest.mark.parametrize("value", ["harborrag-workspace", "a/b/c", "/b", "a/ "])
def test_connection_ref_rejects_anything_but_two_parts(value: str) -> None:
    """A reference without exactly two non-blank parts is refused."""
    with pytest.raises(ValueError, match="project_id/connection_id"):
        ConnectionRef.parse(value)


def _scope(role: str, tenants: frozenset[str]) -> Scope:
    principal = Principal(subject="cli:alex", role=role, tenant_ids=tenants, token_kind="cli")  # type: ignore[arg-type]  # parametrised role literal
    return Scope(principal, "DEMO")


def test_scope_require_refuses_a_low_role() -> None:
    """A role below the minimum is refused."""
    with pytest.raises(HarborAuthError):
        _scope("reader", frozenset({"DEMO"})).require("admin")


def test_scope_require_hides_a_foreign_tenant_as_missing() -> None:
    """A tenant the principal does not hold looks like one that does not exist.

    Mutant killed: the old 403 ``tenant_forbidden``, which confirmed the tenant exists.
    """
    with pytest.raises(HarborNotFoundError, match="^not found$"):
        _scope("owner", frozenset({"OTHER"})).require("reader")


def test_scope_require_refuses_a_wildcard_owner_as_missing() -> None:
    """``*`` names no tenant, so an owner holding only ``*`` acts in none.

    Mutant killed: ``"*" in self.tenant_ids`` kept in ``can_access_tenant``, which lets a
    principal holding ``*`` act in every tenant.
    """
    with pytest.raises(HarborNotFoundError, match="^not found$"):
        _scope("owner", frozenset({"*"})).require("reader")


def test_scope_require_accepts_an_owner_of_the_tenant() -> None:
    """The local operator owns the tenant it acts in and records as a user."""
    scope = _scope("owner", frozenset({"DEMO"}))

    scope.require("admin")

    assert (scope.actor, scope.actor_type) == ("cli:alex", "user")


def test_scope_require_checks_the_tenant_before_the_role() -> None:
    """A low role on a foreign tenant gets 404, not 403.

    Mutant killed: the role check first, which tells a reader the tenant exists.
    """
    with pytest.raises(HarborNotFoundError):
        _scope("reader", frozenset({"OTHER"})).require("admin")
