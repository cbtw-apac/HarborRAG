"""Who is acting and which connection they name, independent of the transport.

The transport verifies credentials and builds the ``Principal`` before an operation runs.
"""

from __future__ import annotations

from dataclasses import dataclass

from harborrag_app.operations.principal import Principal, authorize_role
from harborrag_core.contracts.errors import HarborNotFoundError
from harborrag_core.domain.member import Role
from harborrag_core.security.access_rules import NOT_FOUND_MESSAGE
from harborrag_runtime.application.control_plane.connection_models import ConnectionKey


@dataclass(frozen=True, slots=True)
class Scope:
    """The principal and tenant one operation acts for.

    Attributes:
        principal: Authenticated caller.
        tenant_id: Tenant the operation reads and writes.
    """

    principal: Principal
    tenant_id: str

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
        """``api_key`` or ``user``."""
        return self.principal.kind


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
        """The connection's identity inside ``tenant_id``."""
        return ConnectionKey(tenant_id, self.project_id, self.connection_id)

    def __str__(self) -> str:
        """The connection as ``project_id/connection_id``."""
        return f"{self.project_id}/{self.connection_id}"
