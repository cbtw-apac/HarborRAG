"""Runtime-distinct string identifiers shared by every HarborRAG store.

Access IDs are created only through the ``new_*_id`` helpers so their prefixes stay uniform.
The one reserved ID, ``LOCAL_OPERATOR_GROUP``, has the same shape.
"""

from __future__ import annotations

from typing import TypeVar
from uuid import UUID, uuid4

from pydantic_core import core_schema

TId = TypeVar("TId", bound="HarborId")

USER_ID_PREFIX = "usr_"
GROUP_ID_PREFIX = "grp_"
GRANT_ID_PREFIX = "gnt_"
LOCAL_OPERATOR_GROUP = f"{GROUP_ID_PREFIX}{'0' * 32}"
"""The group the in-process CLI operator acts as. No generated group ID is all zeros."""
RESOURCE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"
"""The shape of a project or source ID a caller names: ASCII letters, digits, ``.``, ``_``,
``:`` or ``-``, starting with a letter or digit.

The HTTP API and the MCP tools both refuse any other ID before it reaches the permission
store. Match it whole (``re.fullmatch``), so a trailing newline cannot pass ``$``.
"""


class HarborId(str):
    """Runtime-distinct, JSON-compatible identifier used across storage systems."""

    @classmethod
    def new(cls: type[TId]) -> TId:
        """Create an identifier from a random UUID."""
        return cls(str(uuid4()))

    @classmethod
    def from_uuid(cls: type[TId], value: UUID) -> TId:
        """Create an identifier from an existing UUID."""
        return cls(str(value))

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: object,
        handler: object,
    ) -> core_schema.CoreSchema:
        """Validate a non-empty string and wrap it in this identifier type."""
        del source_type, handler
        return core_schema.no_info_after_validator_function(
            cls,
            core_schema.str_schema(min_length=1, strip_whitespace=True),
        )


class TenantId(HarborId):
    """Identifies one tenant across HarborRAG stores."""


class DataSourceId(HarborId):
    """Identifies one data source across HarborRAG stores."""


class DocumentId(HarborId):
    """Identifies one document across HarborRAG stores."""


class DocumentVersionId(HarborId):
    """Identifies one document version across HarborRAG stores."""


class ChunkId(HarborId):
    """Identifies one chunk across HarborRAG stores."""


class EntityId(HarborId):
    """Identifies one entity across HarborRAG stores."""


class RelationshipId(HarborId):
    """Identifies one relationship across HarborRAG stores."""


class WorkflowId(HarborId):
    """Identifies one workflow across HarborRAG stores."""


class CheckpointId(HarborId):
    """Identifies one checkpoint across HarborRAG stores."""


class UserId(HarborId):
    """Identifies one access-control user."""


class GroupId(HarborId):
    """Identifies one access-control group."""


class GrantId(HarborId):
    """Identifies one access grant."""


class ApiKeyId(HarborId):
    """Identifies one API key without revealing its secret."""


class ProjectId(HarborId):
    """Identifies one project across HarborRAG stores."""


class SourceId(HarborId):
    """Identifies one source across HarborRAG stores."""


def new_user_id() -> UserId:
    """Create a user ID: ``usr_`` plus 32 hex characters."""
    return UserId(f"{USER_ID_PREFIX}{uuid4().hex}")


def new_group_id() -> GroupId:
    """Create a group ID: ``grp_`` plus 32 hex characters."""
    return GroupId(f"{GROUP_ID_PREFIX}{uuid4().hex}")


def new_grant_id() -> GrantId:
    """Create a grant ID: ``gnt_`` plus 32 hex characters."""
    return GrantId(f"{GRANT_ID_PREFIX}{uuid4().hex}")
