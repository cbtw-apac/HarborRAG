"""Who is acting and which connection they name, independent of the transport.

The transport verifies credentials and builds the ``Principal`` before an operation runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import assert_never

from harborrag_app.operations.principal import Principal, authorize_role
from harborrag_core.contracts.errors import HarborNotFoundError
from harborrag_core.domain.member import Role
from harborrag_core.security.access_rules import NOT_FOUND_MESSAGE
from harborrag_core.security.grants import CallerAccess, CallerKind
from harborrag_runtime.application.control_plane.connection_models import ConnectionKey

UNAUTHENTICATED = "missing or invalid credentials"
"""The one message of every 401, whatever about the credential failed."""


@dataclass(frozen=True, slots=True)
class Scope:
    """The principal and tenant one operation acts for.

    Attributes:
        principal: Authenticated caller.
        tenant_id: Tenant the operation reads and writes.
        access: The caller, groups and grants that searches and chat read. Over HTTP it
            comes from the verified key, and in the CLI from ``local_operator_access``.
            ``None`` means neither set it, and searches and chat then refuse the caller.
    """

    principal: Principal
    tenant_id: str
    access: CallerAccess | None = None

    def require(self, minimum: Role) -> None:
        """Refuse a caller that does not hold the tenant, then one below ``minimum``.

        Args:
            minimum: Lowest role the operation accepts.

        Raises:
            HarborNotFoundError: The principal does not hold ``tenant_id``, which looks like a
                tenant that does not exist.
            HarborAuthError: The principal's role is below ``minimum``.
        """
        if not self.principal.can_access_tenant(self.tenant_id):
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        authorize_role(self.principal, minimum)

    @property
    def actor(self) -> str:
        """Subject recorded as the author of a change."""
        return self.principal.subject

    @property
    def actor_type(self) -> str:
        """``user`` for a person or a personal key, ``api_key`` for a service key.

        Only a HarborRAG key's caller decides it. Any other credential records its
        principal's kind, so the CLI's local operator records ``user`` although its access
        is a service caller.
        """
        if self.access is None or self.principal.token_kind != "api_key":
            return self.principal.kind
        match self.access.caller.kind:
            case CallerKind.USER:
                return "user"
            case CallerKind.SERVICE:
                return "api_key"
            case _:
                assert_never(self.access.caller.kind)


@dataclass(frozen=True, slots=True)
class ConnectionRef:
    """A connection named as ``project_id/connection_id``.

    Attributes:
        project_id: Project that owns the connection.
        connection_id: Connection within the project.
    """

    project_id: str
    connection_id: str

    @classmethod
    def parse(cls, value: str) -> ConnectionRef:
        """Split ``project_id/connection_id``.

        Args:
            value: The text to split, with one ``/`` between the two names.

        Returns:
            The connection the text names.

        Raises:
            ValueError: ``value`` does not hold exactly one ``/`` between two non-blank parts.
        """
        project_id, separator, connection_id = value.partition("/")
        if not separator or "/" in connection_id:
            raise ValueError("a connection is named project_id/connection_id")
        project_id, connection_id = project_id.strip(), connection_id.strip()
        if not project_id or not connection_id:
            raise ValueError("a connection is named project_id/connection_id")
        return cls(project_id, connection_id)

    def key(self, tenant_id: str) -> ConnectionKey:
        """Return the connection's identity inside ``tenant_id``."""
        return ConnectionKey(tenant_id, self.project_id, self.connection_id)

    def __str__(self) -> str:
        """Return the connection as ``project_id/connection_id``."""
        return f"{self.project_id}/{self.connection_id}"
