"""The access request a tool call must pass before its tool runs.

Identity never comes from tool arguments: the caller is the verified key on the invocation
context. ``tenant_id`` only narrows a call to one tenant the caller's grants reach, and
``project_ids`` and ``source_ids`` only narrow a tool in ``NARROWING_TOOLS`` further. A
tool name missing from the action map gets the reader check, so no tool skips the access
check.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import TypeGuard

from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.domain.validation import TENANT_ID_CHARACTER_MESSAGE, has_invisible_character
from harborrag_core.schemas.ids import RESOURCE_ID_PATTERN, ProjectId, SourceId, TenantId
from harborrag_core.security.access_rules import Action, Narrowing
from harborrag_core.security.context import ALL_TENANTS
from harborrag_engine.security.access_admin_inputs import MAX_TENANT_ID_LENGTH, check_tenant_id
from harborrag_engine.security.access_service import AccessRequest

from .describe_graph import DescribeGraphTool
from .reader_catalog import FETCH_EVIDENCE_SPEC, GET_DOCUMENT_CONTEXT_SPEC
from .retrieval_inputs import optional_text
from .whoami import WHOAMI_TOOL

_TENANT_ARGUMENT = "tenant_id"
_PROJECT_IDS = "project_ids"
_SOURCE_IDS = "source_ids"
_MAX_NARROWING_ID_LENGTH = 128
"""The longest project or source ID a call may name, as on the HTTP search."""
_NARROWING_ID = re.compile(RESOURCE_ID_PATTERN)

MAX_NARROWING_IDS = 20
"""The most projects, and the most sources, one call may name."""

NARROWING_TOOLS: frozenset[str] = frozenset({"vector_search"})
"""The tools whose ``project_ids`` and ``source_ids`` narrow the access request.

Another tool may take arguments of the same names that mean something else, such as the
source scope IDs of ``list_sources``, so no other tool's are read.
"""


def _id_list(description: str) -> dict[str, object]:
    """Return the schema of a list of project or source IDs, with the bounds enforced here."""
    return {
        "type": "array",
        "items": {
            "type": "string",
            "minLength": 1,
            "maxLength": _MAX_NARROWING_ID_LENGTH,
            "pattern": RESOURCE_ID_PATTERN,
        },
        "minItems": 1,
        "maxItems": MAX_NARROWING_IDS,
        "uniqueItems": True,
        "description": description,
    }


NARROWING_PROPERTIES: Mapping[str, object] = MappingProxyType(
    {
        _PROJECT_IDS: _id_list(
            "Project IDs to search within, the `labels.project_id` values `list_sources` "
            "returns. Not `filters.project_id`, a connector's own project field. A project "
            "outside the caller's grants answers not_found. Leave it out to search the whole "
            "scope; an empty list is refused."
        ),
        _SOURCE_IDS: _id_list(
            "ACL source IDs to search within, the `labels.source_id` values `list_sources` "
            "returns. Not the `source_id` field, which names a source scope. A source "
            "outside the caller's grants answers not_found. Leave it out to search the whole "
            "scope; an empty list is refused."
        ),
    }
)
"""The input schema properties of the narrowing lists; copy them into a tool's schema."""

CALLER_ONLY_TOOLS = frozenset({WHOAMI_TOOL, DescribeGraphTool.spec.name})
"""Tools that read no tenant's data: they need a caller but no access check."""

_TOOL_ACTIONS: Mapping[str, Action] = MappingProxyType(
    {
        FETCH_EVIDENCE_SPEC.name: Action.READ_DOCUMENT,
        GET_DOCUMENT_CONTEXT_SPEC.name: Action.READ_DOCUMENT,
    }
)
"""The tools whose action is not ``SEARCH``."""


def tool_action(tool_name: str) -> Action:
    """Return the action a call of ``tool_name`` asks to perform.

    Every name outside the action map searches, unknown ones included, so each gets the
    reader check.
    """
    return _TOOL_ACTIONS.get(tool_name, Action.SEARCH)


def access_request(tool_name: str, arguments: Mapping[str, object]) -> AccessRequest:
    """Build the access request for one tool call.

    ``tenant_id`` is read for every tool, and ``project_ids`` and ``source_ids`` only for
    a tool in ``NARROWING_TOOLS``. Every other argument, identity included, is ignored.

    Args:
        tool_name: Name of the tool called.
        arguments: Arguments as the client sent them.

    Returns:
        The tool's action, with the named tenant, or ``None`` for the caller's own, and the
        named projects and sources.

    Raises:
        HarborValidationError: ``tenant_id`` is present but is not a valid tenant ID once
            stripped. Or a narrowing list is present but is not a list of 1 to 20 unique IDs,
            each matching ``RESOURCE_ID_PATTERN`` in at most 128 characters as sent; the
            message names the argument and never a value.
    """
    narrowing = (
        Narrowing(
            project_ids=frozenset(ProjectId(item) for item in _named_ids(arguments, _PROJECT_IDS)),
            source_ids=frozenset(SourceId(item) for item in _named_ids(arguments, _SOURCE_IDS)),
        )
        if tool_name in NARROWING_TOOLS
        else Narrowing()
    )
    return AccessRequest(tool_action(tool_name), named_tenant(arguments), narrowing)


def _named_ids(arguments: Mapping[str, object], name: str) -> tuple[str, ...]:
    """Return the IDs the list argument ``name`` names, as sent; none when it is absent.

    An empty list is refused rather than read as no narrowing: leaving the argument out is
    how a call searches the whole scope. Each ID is checked as sent and never stripped, so
    a padded or over-long ID is refused like any other malformed one.

    Args:
        arguments: Arguments as the client sent them.
        name: The list argument to read, ``project_ids`` or ``source_ids``.

    Returns:
        The IDs, in the order given.

    Raises:
        HarborValidationError: The argument is present but is not a list of 1 to
            ``MAX_NARROWING_IDS`` unique IDs that each match ``RESOURCE_ID_PATTERN`` in at
            most 128 characters. Every case gets the same message, which holds no caller
            value.
    """
    if name not in arguments:
        return ()
    value = arguments[name]
    if not isinstance(value, list):
        raise _malformed(name)
    ids = tuple(item for item in value if _is_narrowing_id(item))
    if len(ids) != len(value) or not 1 <= len(ids) <= MAX_NARROWING_IDS:
        raise _malformed(name)
    if len(set(ids)) != len(ids):
        raise _malformed(name)
    return ids


def _is_narrowing_id(item: object) -> TypeGuard[str]:
    """Whether ``item``, as sent, is a project or source ID a call may name."""
    return (
        isinstance(item, str)
        and len(item) <= _MAX_NARROWING_ID_LENGTH
        and _NARROWING_ID.fullmatch(item) is not None
    )


def _malformed(name: str) -> HarborValidationError:
    """Return the one refusal of a malformed list ``name``; it holds no caller value."""
    return HarborValidationError(
        f"{name} must be a list of 1 to {MAX_NARROWING_IDS} unique IDs, each 1 to "
        f"{_MAX_NARROWING_ID_LENGTH} ASCII letters, digits, '.', '_', ':' or '-', starting "
        "with a letter or digit"
    )


def named_tenant(arguments: Mapping[str, object]) -> TenantId | None:
    """Return the stripped tenant the arguments name, or ``None`` when they name none.

    ``*`` once meant every tenant. It is refused, so it never reaches the access check as
    a literal tenant. An invisible or control character, which ``has_invisible_character``
    finds, is refused before stripping, with the text the HTTP API uses, so a trailing line
    break or line separator is refused rather than dropped. PostgreSQL would fail a NUL's
    lookup as an outage. Any other surface that takes a tenant from a caller, such as a
    query parameter, checks it here too.

    Args:
        arguments: The caller's arguments or query parameters; only ``tenant_id`` is read.

    Returns:
        The named tenant, or ``None`` when ``tenant_id`` is absent.

    Raises:
        HarborValidationError: ``tenant_id`` is present but holds an invisible or control
            character, is not a string of 1 to 128 characters once stripped, is ``*``, or is
            not an ID ``check_tenant_id`` accepts.
    """
    raw = arguments.get(_TENANT_ARGUMENT)
    if isinstance(raw, str) and has_invisible_character(raw):
        raise HarborValidationError(TENANT_ID_CHARACTER_MESSAGE)
    named = optional_text(arguments, _TENANT_ARGUMENT)
    if named is None:
        return None
    if named == ALL_TENANTS:
        raise HarborValidationError(f"{_TENANT_ARGUMENT} must name one tenant, not {ALL_TENANTS}")
    if len(named) > MAX_TENANT_ID_LENGTH:
        raise HarborValidationError(
            f"{_TENANT_ARGUMENT} must be at most {MAX_TENANT_ID_LENGTH} characters"
        )
    tenant = TenantId(named)
    check_tenant_id(tenant)
    return tenant
