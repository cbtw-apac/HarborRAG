"""Label backfill of the FalkorDB graph: count, stamp and audit the label properties.

Statements set label properties by name, never a whole property map, and carry every label
value and ID as a parameter. Labels of another tenant are refused before any statement
runs. A stamp changes no ID, no other property and no record outside rule GL.

Every count reads one record family on its own, under the client's configured operation
timeout (``FalkorDBGraphConfig.operation_timeout_seconds``, also its socket timeout)
instead of FalkorDB's 1 s default read limit. A large tenant raises that one setting. A
timeout of the server or of the socket surfaces as a storage timeout naming the family. A
server ``TIMEOUT_MAX`` below the limit surfaces as ``GraphTimeLimitRefusedError``. A read of
a tenant graph that was never written surfaces as ``HarborStorageNotFoundError`` and creates
no graph.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from harborrag_adapters.repositories.errors import (
    HarborStorageConfigurationError,
    HarborStorageNotFoundError,
    HarborStorageTimeoutError,
    StorageErrorContext,
    StorageFailure,
    storage_failure_error,
)
from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.ingestion.label_rules import require_tenant_labels
from harborrag_core.ingestion.labels import (
    LABEL_PAYLOAD_KEYS,
    LABEL_SOURCE_KEY,
    LABEL_TENANT_KEY,
    SourceLabels,
)
from harborrag_core.ports.labels import GraphLabelSelection
from harborrag_core.storage import StorageFamily, StorageOperationContext

from .client import FalkorDBClient
from .knowledge_support import RELATIONSHIP_TYPES, TENANT_OWNED, is_query_timeout
from .mapping import FalkorDBMapper

_COUNT_COLUMN = "records"
"""Column every count and stamp statement returns its number of records under."""

_OWNERS_COLUMN = "owners"
"""Column the audit statement returns its ``[version, source scope, build, records]`` lists in."""

_ABOVE_TIMEOUT_MAX = "cannot exceed the timeout_max"
"""Lower-cased text of FalkorDB's refusal of a query limit above its ``TIMEOUT_MAX``."""

_EMPTY_KEY = "invalid graph operation on empty key"
"""Lower-cased text of FalkorDB's answer to a read of a graph key that does not exist."""

_BACKEND = "falkordb"
_INSTANCE = "knowledge_graph"
_KNOWLEDGE_NODES = "(node:KnowledgeNode)"
_TOPOLOGY_RECORDS = "(record:TopologyRecord)"
_TOPOLOGY_LINKS = "()-[link]->(target:TopologyRecord)"
"""Topology edges, matched through their target so a selected build's read starts at the build.

Every topology writer ends its edges at a TopologyRecord of the edge's own build.
"""
_TENANT_LABEL = (LABEL_TENANT_KEY,)


class GraphTimeLimitRefusedError(HarborStorageConfigurationError, HarborUnavailableError):
    """FalkorDB refuses a label read's time limit because its ``TIMEOUT_MAX`` is lower.

    Not transient: the operator sets FalkorDB's ``TIMEOUT_MAX`` to 0, or at least to the
    client's operation timeout, before the run is retried.
    """


@dataclass(frozen=True, slots=True)
class _Family:
    """One record family: what matches it, what selects it and which labels it carries.

    Attributes:
        name: Plain name of the family for error messages; never holds an ID.
        pattern: Cypher MATCH pattern that binds the record to ``variable``.
        variable: Cypher variable of the record.
        predicate: Condition the family's counted or stamped records satisfy.
        keys: Label keys the family's records carry and its stamp sets.
        probed: Counted before its stamp, so a family with nothing to change takes no
            write. Each relationship type is probed: most hold nothing on a given page.
    """

    name: str
    pattern: str
    variable: str
    predicate: str
    keys: tuple[str, ...] = LABEL_PAYLOAD_KEYS
    probed: bool = False

    def mislabelled(self) -> str:
        """Return the predicate of a record missing one of ``keys`` or holding another value."""
        return _missing_or_other(self.variable, self.keys)

    def count(self) -> str:
        """Return the statement that counts this family's mislabelled records."""
        return (
            f"MATCH {self.pattern} WHERE {self.predicate} AND {self.mislabelled()} "
            f"RETURN count({self.variable}) AS {_COUNT_COLUMN}"
        )

    def count_by_owner(self, owner: _Owner) -> str:
        """Return the statement that counts the records with no known source label by owner.

        It returns one row that holds every owner, because FalkorDB drops the rows above
        its ``RESULTSET_SIZE`` without an error and those records would go uncounted.
        """
        return (
            f"MATCH {self.pattern} WHERE {self.predicate} AND {_unknown_source(self.variable)} "
            f"WITH {owner.version_id} AS version_id, {owner.source_scope_id} AS source_scope_id, "
            f"{owner.build_id} AS build_id, count({self.variable}) AS {_COUNT_COLUMN} "
            f"RETURN collect([version_id, source_scope_id, build_id, {_COUNT_COLUMN}]) "
            f"AS {_OWNERS_COLUMN}"
        )

    def stamp(self) -> str:
        """Return the statement that sets ``keys`` on this family's mislabelled records."""
        assignments = ", ".join(f"{self.variable}.{key} = ${key}" for key in self.keys)
        return (
            f"MATCH {self.pattern} WHERE {self.predicate} AND {self.mislabelled()} "
            f"SET {assignments} RETURN count({self.variable}) AS {_COUNT_COLUMN}"
        )


@dataclass(frozen=True, slots=True)
class _Owner:
    """What a ``GraphLabelSelection`` selects a family's record by, as Cypher expressions.

    An expression is null for a record that the selection's field cannot select.

    Attributes:
        version_id: Document version of a knowledge record.
        source_scope_id: Source scope of a knowledge record without a document.
        build_id: Build of a topology record.
    """

    version_id: str = "null"
    source_scope_id: str = "null"
    build_id: str = "null"


def _missing_or_other(variable: str, keys: Sequence[str]) -> str:
    """Return the predicate of a record missing one of ``keys`` or holding another value."""
    missing_or_other = " OR ".join(
        f"{variable}.{key} IS NULL OR {variable}.{key} <> ${key}" for key in keys
    )
    return f"({missing_or_other})"


def _of_tenant(variable: str) -> str:
    """Return the predicate of a record of the context's tenant."""
    return f"{variable}.tenant_id = $tenant_id"


def _rule_gl(variable: str) -> str:
    """Return the predicate of a tenant's knowledge record that needs all three labels."""
    return (
        f"{_of_tenant(variable)}"
        f" AND {variable}.ownership_scope <> '{TENANT_OWNED}'"
        f" AND coalesce({variable}.placeholder, false) = false"
    )


def _tenant_label_only(variable: str) -> str:
    """Return the predicate of a TENANT-owned or placeholder record of the tenant."""
    return (
        f"{_of_tenant(variable)}"
        f" AND ({variable}.ownership_scope = '{TENANT_OWNED}'"
        f" OR coalesce({variable}.placeholder, false) = true)"
    )


def _selected_knowledge(variable: str, selection: GraphLabelSelection) -> str:
    """Return the predicate of the knowledge records a ``GraphLabelSelection`` names.

    Only the branches the selection fills are written. With both, FalkorDB cannot use the
    ``document_version_id`` index, and a page would then walk every edge of the tenant.
    """
    branches = []
    if selection.version_ids:
        branches.append(f"{variable}.document_version_id IN $version_ids")
    if selection.source_scope_ids:
        branches.append(
            f"({variable}.document_id IS NULL AND {variable}.source_scope_id IN $source_scope_ids)"
        )
    return f"{_rule_gl(variable)} AND ({' OR '.join(branches)})"


def _selected_topology(variable: str) -> str:
    """Return the predicate of a topology record of one of the selected builds."""
    return f"{_of_tenant(variable)} AND {variable}.build_id IN $build_ids"


def _knowledge_owner(variable: str) -> _Owner:
    """Return the owner of a knowledge record, by the rules of ``_selected_knowledge``."""
    return _Owner(
        version_id=f"{variable}.document_version_id",
        source_scope_id=(
            f"CASE WHEN {variable}.document_id IS NULL THEN {variable}.source_scope_id END"
        ),
    )


def _unknown_source(variable: str) -> str:
    """Return the predicate of a record whose source label is missing or not a known one."""
    key = LABEL_SOURCE_KEY
    return f"({variable}.{key} IS NULL OR NOT {variable}.{key} IN $known_source_ids)"


def _relation_families(
    name: str, predicate: str, keys: tuple[str, ...] = LABEL_PAYLOAD_KEYS
) -> list[_Family]:
    """Return one probed family per knowledge relationship type, each with its own index."""
    return [
        _Family(
            f"{name} {relationship_type}",
            f"()-[relation:{relationship_type}]->()",
            "relation",
            predicate,
            keys,
            probed=True,
        )
        for relationship_type in RELATIONSHIP_TYPES
    ]


def _tenant_label_families() -> list[_Family]:
    """Return the families of TENANT-owned and placeholder records: tenant label only."""
    return [
        _Family(
            "tenant-label nodes",
            _KNOWLEDGE_NODES,
            "node",
            _tenant_label_only("node"),
            _TENANT_LABEL,
        ),
        *_relation_families(
            "tenant-label relations", _tenant_label_only("relation"), _TENANT_LABEL
        ),
    ]


def _selected_families(selection: GraphLabelSelection) -> list[_Family]:
    """Return the families a selection names; none holds a TENANT-owned or placeholder record.

    A kind of record the selection names none of has no family, so it costs no read.
    """
    families = []
    if selection.version_ids or selection.source_scope_ids:
        families += [
            _Family(
                "knowledge nodes",
                _KNOWLEDGE_NODES,
                "node",
                _selected_knowledge("node", selection),
            ),
            *_relation_families("knowledge relations", _selected_knowledge("relation", selection)),
        ]
    if selection.build_ids:
        families += [
            _Family("topology records", _TOPOLOGY_RECORDS, "record", _selected_topology("record")),
            _Family(
                "topology edges",
                _TOPOLOGY_LINKS,
                "link",
                f"target.build_id IN $build_ids AND {_selected_topology('link')}",
            ),
        ]
    return families


def _audited_families() -> list[tuple[_Family, _Owner]]:
    """Return every family that needs a source label, each with the owner of its records.

    An edge has a build only when its target is of the same build, because a selection
    needs both. TENANT-owned and placeholder records need no source label.
    """
    relations = _relation_families("knowledge relations", _rule_gl("relation"))
    return [
        (
            _Family("knowledge nodes", _KNOWLEDGE_NODES, "node", _rule_gl("node")),
            _knowledge_owner("node"),
        ),
        *((family, _knowledge_owner("relation")) for family in relations),
        (
            _Family("topology records", _TOPOLOGY_RECORDS, "record", _of_tenant("record")),
            _Owner(build_id="record.build_id"),
        ),
        (
            _Family("topology edges", _TOPOLOGY_LINKS, "link", _of_tenant("link")),
            _Owner(build_id="CASE WHEN target.build_id = link.build_id THEN link.build_id END"),
        ),
    ]


def _tenant_parameters(context: StorageOperationContext) -> dict[str, Any]:
    """Return the tenant and its tenant label: the graph's tenant is the label it carries."""
    tenant_id = str(context.tenant_id)
    return {"tenant_id": tenant_id, LABEL_TENANT_KEY: tenant_id}


def _selection_parameters(
    labels: SourceLabels,
    selection: GraphLabelSelection,
    *,
    context: StorageOperationContext,
) -> dict[str, Any]:
    """Refuse another tenant's labels, then return the parameters of every statement.

    Args:
        labels: The labels the selected records must carry.
        selection: Which records the statements select.
        context: Storage context of the tenant that owns the records.

    Returns:
        The tenant, the selected IDs as lists, and the labels under their payload keys.

    Raises:
        SourceLabelsInvalidError: The labels name another tenant than the context.
    """
    require_tenant_labels(labels, str(context.tenant_id))
    return {
        "tenant_id": str(context.tenant_id),
        "version_ids": list(selection.version_ids),
        "source_scope_ids": list(selection.source_scope_ids),
        "build_ids": list(selection.build_ids),
        **labels.payload(),
    }


@contextmanager
def _translated_label_errors(operation: str, limit_ms: int) -> Iterator[None]:
    """Raise a statement's timeout, FalkorDB's refusal of ``limit_ms`` or a missing graph.

    A timeout becomes a retryable ``HarborStorageTimeoutError``, whether FalkorDB stopped the
    query or the client stopped waiting for its answer. A ``TIMEOUT_MAX`` below
    ``limit_ms`` becomes ``GraphTimeLimitRefusedError``, which is not retryable. A read of
    a graph never written becomes ``HarborStorageNotFoundError``. Any other error, such as
    a malformed statement, passes through unchanged. Messages name ``operation`` and hold
    no ID.
    """
    try:
        yield
    except Exception as error:
        context = StorageErrorContext(
            family=StorageFamily.GRAPH,
            backend=_BACKEND,
            instance_name=_INSTANCE,
            operation=operation,
        )
        reason = str(error).casefold()
        if isinstance(error, HarborStorageTimeoutError) or is_query_timeout(error):
            raise storage_failure_error(StorageFailure.TIMEOUT, context) from error
        if _ABOVE_TIMEOUT_MAX in reason:
            raise GraphTimeLimitRefusedError(
                f"{_BACKEND} {operation} failed: FalkorDB TIMEOUT_MAX is below the "
                f"{limit_ms} ms label read limit; set TIMEOUT_MAX to 0 or to at least "
                f"{limit_ms}",
                context=context,
            ) from error
        if _EMPTY_KEY in reason:
            raise HarborStorageNotFoundError(
                f"{_BACKEND} {operation} failed: the tenant's graph does not exist",
                context=context,
            ) from error
        raise


def _total(rows: Sequence[Mapping[str, Any]]) -> int:
    """Add up the counts a statement returned."""
    return sum(int(row[_COUNT_COLUMN]) for row in rows)


async def _read_counts(
    database: FalkorDBClient, family: _Family, statement: str, parameters: Mapping[str, Any]
) -> Sequence[Mapping[str, Any]]:
    """Return the rows of one family's count, read under the client's limit."""
    limit_ms = database.operation_timeout_ms
    with _translated_label_errors(f"graph label count of {family.name}", limit_ms):
        result = await database.read(statement, parameters, timeout_ms=limit_ms)
    return FalkorDBMapper.rows(result)


async def _count(database: FalkorDBClient, family: _Family, parameters: Mapping[str, Any]) -> int:
    """Count one family's mislabelled records in one read."""
    return _total(await _read_counts(database, family, family.count(), parameters))


def _unreported(rows: Sequence[Mapping[str, Any]], reported: GraphLabelSelection) -> int:
    """Add up an audit's counts, without the owners ``reported`` selects.

    The owners are compared here and not in the statement: ``NOT ... IN`` is null in Cypher
    for a record without the property, which would leave the record uncounted.
    """
    selected = (
        frozenset(reported.version_ids),
        frozenset(reported.source_scope_ids),
        frozenset(reported.build_ids),
    )
    return sum(
        int(records)
        for row in rows
        for *owner, records in row[_OWNERS_COLUMN]
        if not any(key in ids for key, ids in zip(owner, selected, strict=True))
    )


async def _stamp_families(
    database: FalkorDBClient, families: Sequence[_Family], parameters: Mapping[str, Any]
) -> int:
    """Stamp each family's mislabelled records; a probed family is counted first.

    A stamp runs under the client's limit, as a count does. Without one, FalkorDB's own
    ``TIMEOUT_DEFAULT`` stops it, whatever limit the operator configured.
    """
    limit_ms = database.operation_timeout_ms
    stamped = 0
    for family in families:
        if family.probed and not await _count(database, family, parameters):
            continue
        operation = f"graph label stamp of {family.name}"
        with _translated_label_errors(operation, limit_ms):
            result = await database.write(family.stamp(), parameters, timeout_ms=limit_ms)
        stamped += _total(FalkorDBMapper.rows(result))
    return stamped


async def _count_families(
    database: FalkorDBClient, families: Sequence[_Family], parameters: Mapping[str, Any]
) -> int:
    """Count each family's mislabelled records, one read per family."""
    counted = 0
    for family in families:
        counted += await _count(database, family, parameters)
    return counted


async def count_mislabelled(
    database: FalkorDBClient,
    labels: SourceLabels,
    selection: GraphLabelSelection,
    *,
    context: StorageOperationContext,
) -> int:
    """Count the selected records missing a label or holding another one, family by family.

    Args:
        database: Graph to read.
        labels: The labels the selected records must carry.
        selection: Which records to check.
        context: Storage context of the tenant that owns the records.

    Returns:
        The number of mislabelled selected records.

    Raises:
        SourceLabelsInvalidError: The labels name another tenant. Nothing is read.
        HarborStorageTimeoutError: A family's read outlived the client's operation timeout.
        GraphTimeLimitRefusedError: FalkorDB's ``TIMEOUT_MAX`` is below that timeout.
        HarborStorageNotFoundError: The tenant's graph was never written.
    """
    parameters = _selection_parameters(labels, selection, context=context)
    return await _count_families(database, _selected_families(selection), parameters)


async def stamp(
    database: FalkorDBClient,
    labels: SourceLabels,
    selection: GraphLabelSelection,
    *,
    context: StorageOperationContext,
) -> int:
    """Set the three labels on the selected mislabelled records, one statement per family.

    Each relationship type is counted first and written only when it holds a record to
    change. Safe to run again: a record that already carries its labels is not matched.

    Args:
        database: Graph to write to.
        labels: The labels to set.
        selection: Which records to stamp.
        context: Storage context of the tenant that owns the records.

    Returns:
        Records changed; 0 when every selected record already carries its labels.

    Raises:
        SourceLabelsInvalidError: The labels name another tenant. Nothing is read or written.
        HarborStorageTimeoutError: A family's statement outlived its time limit.
        GraphTimeLimitRefusedError: FalkorDB's ``TIMEOUT_MAX`` is below the read limit.
    """
    parameters = _selection_parameters(labels, selection, context=context)
    return await _stamp_families(database, _selected_families(selection), parameters)


async def count_unlabelled(
    database: FalkorDBClient,
    *,
    known_source_ids: Collection[str],
    reported: GraphLabelSelection,
    context: StorageOperationContext,
) -> int:
    """Count the tenant's records that lack a known source label, outside ``reported``.

    Each family's read returns its counts by owner, one entry for each document version,
    source scope or build with an unlabelled record.

    Args:
        database: Graph to read.
        known_source_ids: Source IDs that exist in PostgreSQL.
        reported: What the run already counted as mislabelled; its records are left out.
        context: Storage context of the tenant that owns the records.

    Returns:
        The number of unlabelled records, every TopologyRecord node and edge included.

    Raises:
        HarborStorageTimeoutError: A family's read outlived the client's operation timeout.
        GraphTimeLimitRefusedError: FalkorDB's ``TIMEOUT_MAX`` is below that timeout.
        HarborStorageNotFoundError: The tenant's graph was never written.
    """
    parameters = {
        "tenant_id": str(context.tenant_id),
        "known_source_ids": sorted(known_source_ids),
    }
    counted = 0
    for family, owner in _audited_families():
        statement = family.count_by_owner(owner)
        counted += _unreported(
            await _read_counts(database, family, statement, parameters), reported
        )
    return counted


async def count_tenant_records_mislabelled(
    database: FalkorDBClient, *, context: StorageOperationContext
) -> int:
    """Count the tenant's TENANT-owned and placeholder records lacking the tenant label.

    Args:
        database: Graph to read.
        context: Storage context of the tenant; its tenant is the label they must carry.

    Returns:
        The number of such records.

    Raises:
        HarborStorageTimeoutError: A family's read outlived the client's operation timeout.
        GraphTimeLimitRefusedError: FalkorDB's ``TIMEOUT_MAX`` is below that timeout.
        HarborStorageNotFoundError: The tenant's graph was never written.
    """
    return await _count_families(database, _tenant_label_families(), _tenant_parameters(context))


async def stamp_tenant_records(
    database: FalkorDBClient, *, context: StorageOperationContext
) -> int:
    """Set the tenant label alone on the tenant's TENANT-owned and placeholder records.

    Args:
        database: Graph to write to.
        context: Storage context of the tenant; its tenant is the label set.

    Returns:
        Records changed; 0 when every such record already carries the tenant label.

    Raises:
        HarborStorageTimeoutError: A family's statement outlived its time limit.
        GraphTimeLimitRefusedError: FalkorDB's ``TIMEOUT_MAX`` is below the read limit.
    """
    return await _stamp_families(database, _tenant_label_families(), _tenant_parameters(context))
