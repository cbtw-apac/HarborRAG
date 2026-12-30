"""The label backfill's Cypher: what each statement selects, sets, and how it is read."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast

import pytest
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from harborrag_adapters.repositories.errors import (
    HarborStorageConfigurationError,
    HarborStorageNotFoundError,
    HarborStorageTimeoutError,
)
from harborrag_adapters.repositories.graph.falkordb import (
    FalkorDBGraphConfig,
    FalkorKnowledgeGraphRepository,
)
from harborrag_adapters.repositories.graph.falkordb import client as client_module
from harborrag_adapters.repositories.graph.falkordb.client import FalkorDBClient
from harborrag_adapters.repositories.graph.falkordb.knowledge_labels import (
    GraphTimeLimitRefusedError,
)
from harborrag_adapters.repositories.graph.falkordb.knowledge_support import RELATIONSHIP_TYPES
from harborrag_core.contracts.errors import (
    HarborUnavailableError,
    LabelGap,
    SourceLabelsInvalidError,
)
from harborrag_core.ingestion.labels import (
    LABEL_PAYLOAD_KEYS,
    LABEL_SOURCE_KEY,
    LABEL_TENANT_KEY,
    SourceLabels,
)
from harborrag_core.ports.labels import GraphLabelSelection
from harborrag_core.storage import StorageOperationContext

from .fakes import (
    FakeFalkorDBClient,
    FakeQueryResult,
    FalkorDBWithGraph,
    HeaderItem,
    client_kwargs,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TENANT = "tenant-1"
CONTEXT = StorageOperationContext.system(TENANT)
LABELS = SourceLabels(TENANT, "prj_marker_7f3a", "src_marker_9c1e")
KNOWN_SOURCE = "src_known_4b2d"
SELECTION = GraphLabelSelection(
    version_ids=("version-marker-1",),
    build_ids=("build-marker-1",),
    source_scope_ids=("scope-marker-1",),
)
OPERATION_TIMEOUT_MS = 45_000
"""The fake client's configured operation timeout; label reads must ask for exactly it."""
LABEL_FAMILIES = 1 + len(RELATIONSHIP_TYPES) + 2
"""Knowledge nodes, one family per relationship type, TopologyRecord nodes and edges."""
TENANT_FAMILIES = 1 + len(RELATIONSHIP_TYPES)
"""TENANT-owned and placeholder nodes, and TENANT-owned relations of each type."""
TIMED_OUT = "Query timed out"
ABOVE_TIMEOUT_MAX = (
    "The query TIMEOUT parameter value cannot exceed the TIMEOUT_MAX configuration parameter value"
)
"""FalkorDB v4.20.1's refusal of a query limit above ``TIMEOUT_MAX``, recorded live."""
EMPTY_KEY = "Invalid graph operation on empty key"
"""FalkorDB v4.20.1's answer to a read of a graph key that does not exist, recorded live."""
WHOLE_MAP_SET = re.compile(r"\bSET\s+\w+\s*\+?=")
SET_CLAUSE = re.compile(r"\bSET\b(?P<assignments>.*?)\bRETURN\b", re.DOTALL)
ASSIGNED_KEY = re.compile(r"\b\w+\.(\w+)\s*=")
KNOWLEDGE_MATCH = re.compile(r"MATCH \((node):KnowledgeNode\)|MATCH \(\)-\[(relation):\w+\]->\(\)")
TOPOLOGY_MATCH = re.compile(
    r"MATCH \((record):TopologyRecord\)|MATCH \(\)-\[(link)\]->\(\w*:TopologyRecord\)"
)
BY_OWNER = "RETURN collect([version_id, source_scope_id, build_id, records]) AS owners"
"""How the audit returns its counts: one row, whatever the number of owners."""

Statement = tuple[str, dict[str, Any]]


class _CountingClient(FakeFalkorDBClient):
    """``FakeFalkorDBClient`` that answers every statement with one count and logs read limits.

    Args:
        answer: The count every read and write answers.
        owner: Version, source scope and build of the records an audit read counts.

    Attributes:
        operation_timeout_ms: The configured operation timeout the client reports.
    """

    operation_timeout_ms: int = OPERATION_TIMEOUT_MS

    def __init__(self, answer: int = 1, owner: Sequence[str | None] = (None, None, None)) -> None:
        super().__init__()
        self.answer = answer
        self.owner = owner
        self.read_timeouts: list[int | None] = []
        self.write_timeouts: list[int | None] = []

    def _counted(self, statement: str) -> FakeQueryResult:
        """Return ``answer`` as the statement returns it: a count, or a count by owner."""
        if statement.endswith(BY_OWNER):
            return FakeQueryResult([HeaderItem("owners")], [[[[*self.owner, self.answer]]]])
        return FakeQueryResult([HeaderItem("records")], [[self.answer]])

    async def write(  # type: ignore[override]  # the base fake answers writes with nothing
        self, statement: str, parameters: dict[str, Any], *, timeout_ms: int | None = None
    ) -> FakeQueryResult:
        """Record the write and its time limit, then answer that it changed ``answer`` records."""
        await super().write(statement, parameters)
        self.write_timeouts.append(timeout_ms)
        return self._counted(statement)

    async def read(  # type: ignore[override]  # the base fake takes no limit and pops answers
        self, statement: str, parameters: dict[str, Any], *, timeout_ms: int | None = None
    ) -> FakeQueryResult:
        """Record the read and its time limit, then answer ``answer`` records."""
        self.read_calls.append((statement, dict(parameters)))
        self.read_timeouts.append(timeout_ms)
        return self._counted(statement)


class _FailingReadsClient(_CountingClient):
    """Client whose every read fails with a FalkorDB server error.

    Args:
        message: Text of the server's error.
    """

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    async def read(  # type: ignore[override]  # the base fake takes no limit and pops answers
        self, statement: str, parameters: dict[str, Any], *, timeout_ms: int | None = None
    ) -> FakeQueryResult:
        """Record the read, then fail as the server does."""
        await super().read(statement, parameters, timeout_ms=timeout_ms)
        raise ResponseError(self.message)


@dataclass(frozen=True, slots=True)
class _Sent:
    """The statements each port method sent, from its own client.

    Attributes:
        stamp: Client of one ``stamp`` call.
        mislabelled: Client of one ``count_mislabelled`` call.
        unlabelled: Client of one ``count_unlabelled`` call.
        tenant_count: Client of one ``count_tenant_records_mislabelled`` call.
        tenant_stamp: Client of one ``stamp_tenant_records`` call.
    """

    stamp: _CountingClient
    mislabelled: _CountingClient
    unlabelled: _CountingClient
    tenant_count: _CountingClient
    tenant_stamp: _CountingClient

    @property
    def selecting(self) -> list[Statement]:
        """Every statement the selection decides: stamp writes and reads, and its count."""
        return [*self.stamp.write_calls, *self.stamp.read_calls, *self.mislabelled.read_calls]

    @property
    def tenant(self) -> list[Statement]:
        """Every statement the two tenant-record methods sent."""
        return [
            *self.tenant_count.read_calls,
            *self.tenant_stamp.write_calls,
            *self.tenant_stamp.read_calls,
        ]

    @property
    def clients(self) -> tuple[_CountingClient, ...]:
        """The five clients."""
        return (self.stamp, self.mislabelled, self.unlabelled, self.tenant_count, self.tenant_stamp)

    @property
    def everything(self) -> list[Statement]:
        """Every statement the five methods sent."""
        return [*self.selecting, *self.tenant, *self.unlabelled.read_calls]


def _repository(client: FakeFalkorDBClient | FalkorDBClient) -> FalkorKnowledgeGraphRepository:
    """Return a knowledge-graph repository over the client."""
    return FalkorKnowledgeGraphRepository(
        FalkorDBGraphConfig(), client=cast(FalkorDBClient, client)
    )


async def _sent() -> _Sent:
    """Run every label method of the port once, each on its own client."""
    sent = _Sent(*(_CountingClient() for _ in range(5)))
    await _repository(sent.stamp).stamp(LABELS, SELECTION, context=CONTEXT)
    await _repository(sent.mislabelled).count_mislabelled(LABELS, SELECTION, context=CONTEXT)
    await _repository(sent.unlabelled).count_unlabelled(
        known_source_ids={KNOWN_SOURCE}, context=CONTEXT
    )
    await _repository(sent.tenant_count).count_tenant_records_mislabelled(context=CONTEXT)
    await _repository(sent.tenant_stamp).stamp_tenant_records(context=CONTEXT)
    return sent


def _matched_variable(pattern: re.Pattern[str], statement: str) -> str | None:
    """Return the record variable the statement's MATCH binds, if ``pattern`` matches it."""
    found = pattern.search(statement)
    if found is None:
        return None
    return next(group for group in found.groups() if group is not None)


def _record_variable(statement: str) -> str:
    """Return the record variable of a knowledge or topology statement."""
    variable = _matched_variable(KNOWLEDGE_MATCH, statement) or _matched_variable(
        TOPOLOGY_MATCH, statement
    )
    assert variable is not None, statement
    return variable


def _is_tenant_family(statement: str) -> bool:
    """Whether the statement selects TENANT-owned or placeholder records."""
    return "ownership_scope = 'TENANT'" in statement


def _label_family(statements: list[Statement], pattern: re.Pattern[str]) -> list[tuple[str, str]]:
    """Return ``(statement, variable)`` of the all-labels statements ``pattern`` matches."""
    return [
        (statement, variable)
        for statement, _ in statements
        if not _is_tenant_family(statement)
        and (variable := _matched_variable(pattern, statement)) is not None
    ]


def _assigned_keys(statement: str) -> list[str]:
    """Return the sorted property keys the statement's SET clause assigns."""
    set_clause = SET_CLAUSE.search(statement)
    assert set_clause is not None, statement
    return sorted(ASSIGNED_KEY.findall(set_clause.group("assignments")))


@pytest.mark.asyncio
async def test_stamps_set_only_the_label_keys_of_their_records() -> None:
    """The source stamp sets the three label keys; the tenant stamp the tenant key alone.

    Kills the mutant with a whole-map SET (``SET n = …``, ``SET n += …`` or ``SET r = …``),
    which would erase every other property of the stamped records. Also kills the mutant
    that gives TENANT-owned and placeholder records the project and source labels too.
    """
    sent = await _sent()

    source = [statement for statement, _ in sent.stamp.write_calls]
    tenant = [statement for statement, _ in sent.tenant_stamp.write_calls]
    assert len(source) == LABEL_FAMILIES
    assert len(tenant) == TENANT_FAMILIES
    for statement in [*source, *tenant]:
        assert WHOLE_MAP_SET.search(statement) is None, statement
    for statement in source:
        assert _assigned_keys(statement) == sorted(LABEL_PAYLOAD_KEYS), statement
    for statement in tenant:
        assert _assigned_keys(statement) == [LABEL_TENANT_KEY], statement


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["stamp", "stamp_tenant_records"])
async def test_stamp_writes_a_relationship_type_only_when_its_count_finds_records(
    method: str,
) -> None:
    """A relationship type whose count read finds nothing to change gets no write.

    Kills the mutant that writes every relationship type on every call, which takes the
    graph's write lock 19 times for nothing.
    """
    client = _CountingClient(answer=0)
    repository = _repository(client)

    stamped = await (
        repository.stamp(LABELS, SELECTION, context=CONTEXT)
        if method == "stamp"
        else repository.stamp_tenant_records(context=CONTEXT)
    )

    assert stamped == 0
    assert len(client.read_calls) == len(RELATIONSHIP_TYPES)
    expected = ["node", "record", "link"] if method == "stamp" else ["node"]
    assert [_record_variable(statement) for statement, _ in client.write_calls] == expected


@pytest.mark.asyncio
async def test_every_statement_filters_on_the_context_tenant() -> None:
    """Every count, stamp and audit statement keeps to records of the context's tenant.

    With ``tenant_isolation=False`` every tenant shares one graph, and this predicate is
    then all that keeps one tenant's backfill off another tenant's records.

    Kills the mutant "tenant_id filter dropped from a graph label statement".
    """
    sent = await _sent()

    assert len(sent.everything) == (
        3 * LABEL_FAMILIES + 2 * TENANT_FAMILIES + 2 * len(RELATIONSHIP_TYPES)
    )
    for statement, parameters in sent.everything:
        assert f"{_record_variable(statement)}.tenant_id = $tenant_id" in statement, statement
        assert parameters["tenant_id"] == TENANT


@pytest.mark.asyncio
async def test_selection_excludes_tenant_owned_and_placeholder_records() -> None:
    """Every all-labels knowledge statement leaves TENANT records and placeholders out.

    Kills the mutants that drop the ``ownership_scope <> 'TENANT'`` or the placeholder
    filter from any knowledge statement: the backfill would then stamp a shared record or
    a stand-in with one source's labels, and verify would count them as unlabelled.
    """
    sent = await _sent()

    knowledge = _label_family(sent.everything, KNOWLEDGE_MATCH)
    assert len(knowledge) == 3 * (1 + len(RELATIONSHIP_TYPES)) + len(RELATIONSHIP_TYPES)
    for statement, variable in knowledge:
        assert f"{variable}.ownership_scope <> 'TENANT'" in statement, statement
        assert f"coalesce({variable}.placeholder, false) = false" in statement, statement


@pytest.mark.asyncio
async def test_tenant_records_are_read_and_stamped_only_by_the_tenant_methods() -> None:
    """Only the two tenant-record methods select TENANT-owned and placeholder records.

    Kills the mutant that attributes tenant records to a source, by selecting them in
    the source stamp or count; and the mutant that also reads them in
    ``count_unlabelled``, so verify reports each of them twice.
    """
    sent = await _sent()

    others = [*sent.selecting, *sent.unlabelled.read_calls]
    assert not [statement for statement, _ in others if _is_tenant_family(statement)]
    tenant = [statement for statement, _ in sent.tenant]
    assert len(tenant) == 2 * TENANT_FAMILIES + len(RELATIONSHIP_TYPES)
    for statement in tenant:
        variable = _record_variable(statement)
        owned = (
            f"({variable}.ownership_scope = 'TENANT'"
            f" OR coalesce({variable}.placeholder, false) = true)"
        )
        lacks = (
            f"({variable}.{LABEL_TENANT_KEY} IS NULL"
            f" OR {variable}.{LABEL_TENANT_KEY} <> ${LABEL_TENANT_KEY})"
        )
        assert _is_tenant_family(statement), statement
        assert owned in statement, statement
        assert lacks in statement, statement
        assert LABEL_SOURCE_KEY not in statement, statement


@pytest.mark.asyncio
async def test_scope_branch_selects_only_document_less_records() -> None:
    """A knowledge record is selected through its scope only when it has no document.

    Kills the mutant that drops ``document_id IS NULL`` from the scope branch, which
    selects every record of the scope and, when two sources share a scope, stamps one
    source's labels on the other source's documents.
    """
    sent = await _sent()

    knowledge = _label_family(sent.selecting, KNOWLEDGE_MATCH)
    assert len(knowledge) == 2 * (1 + len(RELATIONSHIP_TYPES)) + len(RELATIONSHIP_TYPES)
    for statement, variable in knowledge:
        guarded = (
            f"{variable}.document_id IS NULL AND {variable}.source_scope_id IN $source_scope_ids"
        )
        assert guarded in statement, statement


@pytest.mark.asyncio
async def test_stamp_and_count_match_only_records_whose_labels_differ() -> None:
    """Every all-labels stamp and count statement needs a label to be missing or to differ.

    Kills the mutant that drops the "differs" predicate from the stamp, which rewrites
    every selected record on every run. Also kills the mutant that keeps only the
    ``IS NULL`` half, which leaves a record carrying another source's labels unstamped.
    """
    sent = await _sent()

    assert len(sent.selecting) == LABEL_FAMILIES + len(RELATIONSHIP_TYPES) + LABEL_FAMILIES
    for statement, _ in sent.selecting:
        variable = _record_variable(statement)
        for key in LABEL_PAYLOAD_KEYS:
            assert f"{variable}.{key} IS NULL OR {variable}.{key} <> ${key}" in statement


@pytest.mark.asyncio
async def test_count_unlabelled_counts_sources_outside_the_known_set() -> None:
    """Every all-labels audit statement counts a source label missing or not known.

    Kills the mutant that counts only a missing ``harbor_source_id``, which lets records
    labelled with a deleted source pass verify.
    """
    sent = await _sent()

    audit = [statement for statement, _ in sent.unlabelled.read_calls]
    assert len(audit) == LABEL_FAMILIES
    assert {_record_variable(statement) for statement in audit} == {
        "node",
        "relation",
        "record",
        "link",
    }
    for statement in audit:
        variable = _record_variable(statement)
        unknown = (
            f"({variable}.{LABEL_SOURCE_KEY} IS NULL"
            f" OR NOT {variable}.{LABEL_SOURCE_KEY} IN $known_source_ids)"
        )
        assert unknown in statement, statement


@pytest.mark.asyncio
async def test_count_unlabelled_returns_every_owner_in_one_row() -> None:
    """Each audit statement collects its counts by owner into one row.

    Kills the mutant that returns one row per owner: FalkorDB silently drops the rows above
    its ``RESULTSET_SIZE``, 10,000 in its Docker image, so verify would undercount.
    """
    sent = await _sent()

    statements = [statement for statement, _ in sent.unlabelled.read_calls]
    assert [item for item in statements if not item.endswith(BY_OWNER)] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "counted"),
    [
        (("version-marker-1", None, None), 0),
        ((None, "scope-marker-1", None), 0),
        ((None, None, "build-marker-1"), 0),
        (("version-gone", None, None), LABEL_FAMILIES),
        ((None, "scope-gone", None), LABEL_FAMILIES),
        ((None, None, "build-gone"), LABEL_FAMILIES),
        ((None, None, None), LABEL_FAMILIES),
        (("scope-marker-1", "build-marker-1", "version-marker-1"), LABEL_FAMILIES),
    ],
)
async def test_count_unlabelled_leaves_out_only_the_owners_already_reported(
    owner: tuple[str | None, str | None, str | None], counted: int
) -> None:
    """An owner is left out only by its own field of the reported selection.

    Kills the mutants that leave out a record without a version, scope or build, or that
    compare an ID with another kind's: such a record would be reported nowhere.
    """
    client = _CountingClient(owner=owner)

    unlabelled = await _repository(client).count_unlabelled(
        known_source_ids={KNOWN_SOURCE}, reported=SELECTION, context=CONTEXT
    )

    assert unlabelled == counted


@pytest.mark.asyncio
async def test_topology_selection_is_by_build_id_on_the_edge_and_its_target() -> None:
    """TopologyRecord nodes and edges are selected by build, never by document version.

    A selected edge is also matched through its target's build, so the read starts from
    the build's TopologyRecord nodes. The tenant-wide audit names no build, and takes an
    edge's build as its owner only when its target is of that build too.

    Kills the mutant that selects topology records by ``document_version_id``: unified
    entities and their edges carry no version, so verify would fail forever. Kills the
    mutant that drops the target's build filter, which makes every page walk every edge
    into a TopologyRecord: 0.6 s at 400,000 edges, a cost only this test can see. Kills
    the mutant that adds the build filter to the audit, which has no build to name. Kills
    the mutant that takes an edge's own build as its owner whatever its target: the audit
    would leave out an edge that no selection reaches.
    """
    sent = await _sent()

    selected = _label_family(sent.selecting, TOPOLOGY_MATCH)
    assert {variable for _, variable in selected} == {"record", "link"}
    for statement, variable in selected:
        assert f"{variable}.build_id IN $build_ids" in statement, statement
        assert "document_version_id" not in statement, statement
        assert "document_id" not in statement, statement
        if variable == "link":
            assert "MATCH ()-[link]->(target:TopologyRecord)" in statement, statement
            assert "target.build_id IN $build_ids" in statement, statement
    for _, parameters in sent.selecting:
        assert parameters["build_ids"] == list(SELECTION.build_ids)
    audit = _label_family(sent.unlabelled.read_calls, TOPOLOGY_MATCH)
    assert {variable for _, variable in audit} == {"record", "link"}
    assert not [statement for statement, _ in audit if "$build_ids" in statement]
    assert [
        "CASE WHEN target.build_id = link.build_id THEN link.build_id END AS build_id" in statement
        for statement, variable in audit
        if variable == "link"
    ] == [True]


@pytest.mark.asyncio
async def test_label_reads_run_one_family_each_under_the_client_operation_timeout() -> None:
    """Each count reads one family, with no UNION, under the client's operation timeout.

    Kills the mutant that reads the families as one UNION ALL, which ran 1.45 s per page
    at 605,000 nodes and hit FalkorDB's 1 s read limit. Kills the mutant that sends no
    time limit, so each read stops at the server's default 1 s, and the mutant that takes
    the limit from anything but the client's configured operation timeout.
    """
    sent = await _sent()

    assert not [statement for statement, _ in sent.everything if "UNION" in statement]
    assert len(sent.mislabelled.read_calls) == LABEL_FAMILIES
    assert len(sent.tenant_count.read_calls) == TENANT_FAMILIES
    assert len(sent.unlabelled.read_calls) == LABEL_FAMILIES
    assert len(sent.stamp.read_calls) == len(RELATIONSHIP_TYPES)
    assert len(sent.tenant_stamp.read_calls) == len(RELATIONSHIP_TYPES)
    limits = {limit for client in sent.clients for limit in client.read_timeouts}
    assert limits == {OPERATION_TIMEOUT_MS}


@pytest.mark.asyncio
async def test_label_stamps_run_under_the_client_operation_timeout() -> None:
    """Kills the mutant that stamps without a limit, so ``TIMEOUT_DEFAULT`` stops the write.

    The operator is told to raise the operation timeout, which would then change nothing.
    """
    sent = await _sent()

    limits = {limit for client in sent.clients for limit in client.write_timeouts}
    assert limits == {OPERATION_TIMEOUT_MS}


@pytest.mark.asyncio
async def test_a_page_of_versions_is_selected_through_the_version_index_alone() -> None:
    """Kills the mutant that always writes the scope branch beside the version one.

    With an ``OR`` FalkorDB falls back to the tenant index, so every page walks every edge
    of the tenant and a backfill grows with the square of its documents.
    """
    client = _CountingClient()
    page = GraphLabelSelection(version_ids=SELECTION.version_ids)

    await _repository(client).count_mislabelled(LABELS, page, context=CONTEXT)

    statements = [statement for statement, _ in client.read_calls]
    assert len(statements) == 1 + len(RELATIONSHIP_TYPES)
    for statement in statements:
        assert "document_version_id IN $version_ids" in statement
        assert "source_scope_id" not in statement


@pytest.mark.asyncio
async def test_label_values_travel_as_parameters() -> None:
    """No label value or selected ID is written into a statement's text.

    Kills the mutant that formats a label or ID into the Cypher text, which turns a source
    or project ID into injectable query text (security-and-pii SEC-7).
    """
    sent = await _sent()

    values = [
        *LABELS.payload().values(),
        *SELECTION.version_ids,
        *SELECTION.build_ids,
        *SELECTION.source_scope_ids,
        KNOWN_SOURCE,
    ]
    for statement, _ in sent.everything:
        for value in values:
            assert value not in statement, value
    for _, parameters in sent.selecting:
        assert {key: parameters[key] for key in LABEL_PAYLOAD_KEYS} == LABELS.payload()
    for _, parameters in sent.tenant:
        assert parameters == {"tenant_id": TENANT, LABEL_TENANT_KEY: TENANT}
    for _, parameters in sent.unlabelled.read_calls:
        assert parameters == {"tenant_id": TENANT, "known_source_ids": [KNOWN_SOURCE]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method", ["count_mislabelled", "count_unlabelled", "count_tenant_records_mislabelled"]
)
async def test_a_server_query_timeout_is_a_storage_timeout_naming_the_family(
    method: str,
) -> None:
    """FalkorDB's "Query timed out" becomes a retryable storage timeout with no ID in it.

    Kills the mutant that lets the server error through untranslated, which the CLI shows
    as ``internal_error`` with no hint that the graph ran out of time.
    """
    client = _FailingReadsClient(TIMED_OUT)

    with pytest.raises(HarborStorageTimeoutError) as timed_out:
        await _first_count(_repository(client), method)

    message = str(timed_out.value)
    family = (
        "tenant-label nodes" if method == "count_tenant_records_mislabelled" else "knowledge nodes"
    )
    assert message == f"falkordb graph label count of {family} failed: timed out"
    assert timed_out.value.context.retryable
    assert isinstance(timed_out.value.__cause__, ResponseError)
    assert len(client.read_calls) == 1
    for value in (TENANT, *LABELS.payload().values(), *SELECTION.version_ids, KNOWN_SOURCE):
        assert value not in message


class _SilentGraph:
    """Vendor graph whose answers never arrive within the socket's time limit."""

    async def ro_query(self, statement: str, params: dict[str, Any], *, timeout: int) -> object:
        """Fail as redis does when a socket read outlives ``socket_timeout``."""
        raise RedisTimeoutError("Timeout reading from localhost:6379")

    query = ro_query


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "operation"),
    [
        ("count_mislabelled", "count of knowledge nodes"),
        ("count_unlabelled", "count of knowledge nodes"),
        ("count_tenant_records_mislabelled", "count of tenant-label nodes"),
        ("stamp", "stamp of knowledge nodes"),
    ],
)
async def test_a_socket_timeout_is_a_storage_timeout_naming_the_family(
    monkeypatch: pytest.MonkeyPatch, method: str, operation: str
) -> None:
    """A socket timeout inside a family's statement names the family, as a server one does.

    The socket and the query have the same time limit, so either can end a slow read. The
    real client runs here, because it translates the socket's timeout first.

    Kills the mutant that translates only FalkorDB's own "Query timed out": the operator
    then reads "falkordb read failed", which does not say what was slow.
    """
    monkeypatch.setattr(client_module, "FalkorDB", FalkorDBWithGraph)
    client = FalkorDBClient(**client_kwargs())
    await client.connect()
    monkeypatch.setattr(client, "_graph", _SilentGraph())

    with pytest.raises(HarborStorageTimeoutError) as timed_out:
        await _first_count(_repository(client), method)

    message = str(timed_out.value)
    assert message == f"falkordb graph label {operation} failed: timed out"
    assert timed_out.value.context.retryable
    for value in (TENANT, *LABELS.payload().values(), *SELECTION.version_ids, KNOWN_SOURCE):
        assert value not in message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method", ["count_mislabelled", "count_unlabelled", "count_tenant_records_mislabelled"]
)
async def test_a_limit_above_timeout_max_is_a_storage_configuration_error(method: str) -> None:
    """FalkorDB's refusal of the read limit names ``TIMEOUT_MAX`` and the limit, no ID.

    It is a storage configuration error and not transient. It is also a
    ``HarborUnavailableError``, so the CLI reports it and does not hide it as
    ``internal_error``.

    Kills the mutant that lets the refusal through untranslated, which the CLI shows as
    ``internal_error``; and the mutant that reports it as a retryable timeout, which sends
    the operator to wait instead of changing FalkorDB's ``TIMEOUT_MAX``.
    """
    client = _FailingReadsClient(ABOVE_TIMEOUT_MAX)

    with pytest.raises(GraphTimeLimitRefusedError) as refused:
        await _first_count(_repository(client), method)

    message = str(refused.value)
    assert isinstance(refused.value, HarborStorageConfigurationError)
    assert isinstance(refused.value, HarborUnavailableError)
    assert not isinstance(refused.value, HarborStorageTimeoutError)
    assert not refused.value.context.retryable
    assert "TIMEOUT_MAX" in message
    assert str(OPERATION_TIMEOUT_MS) in message
    assert isinstance(refused.value.__cause__, ResponseError)
    for value in (TENANT, *LABELS.payload().values(), *SELECTION.version_ids, KNOWN_SOURCE):
        assert value not in message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method", ["count_mislabelled", "count_unlabelled", "count_tenant_records_mislabelled"]
)
async def test_a_graph_never_written_is_a_storage_not_found(method: str) -> None:
    """FalkorDB's answer to a read of a missing graph becomes a not-found error with no ID.

    Kills the mutant that lets the answer through untranslated, which the CLI shows as
    ``internal_error`` for a known tenant that has no graph yet.
    """
    client = _FailingReadsClient(EMPTY_KEY)

    with pytest.raises(HarborStorageNotFoundError) as missing:
        await _first_count(_repository(client), method)

    message = str(missing.value)
    assert message.endswith("failed: the tenant's graph does not exist")
    assert not missing.value.context.retryable
    assert isinstance(missing.value.__cause__, ResponseError)
    assert len(client.read_calls) == 1
    for value in (TENANT, *LABELS.payload().values(), *SELECTION.version_ids, KNOWN_SOURCE):
        assert value not in message


async def _first_count(repository: FalkorKnowledgeGraphRepository, method: str) -> int:
    """Call one method of the port with the test's arguments."""
    match method:
        case "stamp":
            return await repository.stamp(LABELS, SELECTION, context=CONTEXT)
        case "count_mislabelled":
            return await repository.count_mislabelled(LABELS, SELECTION, context=CONTEXT)
        case "count_unlabelled":
            return await repository.count_unlabelled(
                known_source_ids={KNOWN_SOURCE}, context=CONTEXT
            )
        case _:
            return await repository.count_tenant_records_mislabelled(context=CONTEXT)


@pytest.mark.asyncio
async def test_other_server_errors_pass_through_untranslated() -> None:
    """A server error that is no timeout, limit refusal or missing graph keeps its own type.

    The port names this case: a malformed statement is a defect of the adapter.

    Kills the mutant that turns every server error into a storage timeout, which would
    make a malformed statement look retryable.
    """
    client = _FailingReadsClient("Unknown function 'labelz'")

    with pytest.raises(ResponseError):
        await _repository(client).count_mislabelled(LABELS, SELECTION, context=CONTEXT)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["stamp", "count_mislabelled"])
async def test_labels_of_another_tenant_are_refused_before_any_statement(method: str) -> None:
    """Labels whose tenant differs from the storage context send no statement.

    Kills the mutant that drops the tenant check or runs it after the first statement,
    which would stamp another tenant's labels on this tenant's records.
    """
    client = _CountingClient()
    foreign = SourceLabels("tenant-2", "prj_marker_7f3a", "src_marker_9c1e")

    with pytest.raises(SourceLabelsInvalidError) as refused:
        await getattr(_repository(client), method)(foreign, SELECTION, context=CONTEXT)

    assert refused.value.gap is LabelGap.DOCUMENT_MISMATCH
    assert client.write_calls == []
    assert client.read_calls == []
