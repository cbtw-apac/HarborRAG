"""Source label rules: the connection mapping, the failure codes, rule GL and the tenant index."""

from __future__ import annotations

import ast
import inspect
import sys
from dataclasses import dataclass

import pytest

from harborrag_core.contracts.errors import (
    HarborValidationError,
    LabelGap,
    MappingGap,
    SourceLabelsInvalidError,
    SourceMappingError,
)
from harborrag_core.domain.connection import Connection
from harborrag_core.domain.project import Project
from harborrag_core.ingestion import labels as labels_module
from harborrag_core.ingestion.label_rules import GraphWriteLabels, source_labels_for
from harborrag_core.ingestion.labels import SourceLabels
from harborrag_core.ingestion.policies import IngestionFailureClassifier, SafeFailure
from harborrag_core.ingestion.states import (
    FailureCategory,
    GraphOwnershipScope,
    is_retryable_failure_code,
)
from harborrag_core.schemas.vector import VectorIndexSpec
from harborrag_core.security.canary_corpus import (
    PROJECT_A,
    PROJECT_INTERNAL,
    TENANT_A,
    TENANT_B,
    canary_source_id,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

TECH_SCOPE = "scope-canary-tech"
EMPLOYEES_SCOPE = "scope-canary-employees"
TECH_WRITER = GraphWriteLabels(
    SourceLabels(TENANT_A, PROJECT_A, canary_source_id("tech")), TECH_SCOPE
)
TENANT_ONLY = {"harbor_tenant_id": TENANT_A}
ALL_THREE = {
    "harbor_tenant_id": TENANT_A,
    "harbor_project_id": PROJECT_A,
    "harbor_source_id": "src_canary_tech",
}

GAP_MESSAGES: list[tuple[MappingGap | LabelGap, str]] = [
    (MappingGap.PROJECT_MISSING, "the connection's project does not exist"),
    (MappingGap.PROJECT_IN_OTHER_TENANT, "the connection's project belongs to another tenant"),
    (MappingGap.SOURCE_MISSING, "the connection has no source record"),
    (
        MappingGap.CHANGED_SINCE_SUBMISSION,
        "the connection's project or source changed after the run was submitted",
    ),
    (LabelGap.RUN_UNLABELLED, "the ingestion run carries no source labels"),
    (LabelGap.DOCUMENT_UNLABELLED, "the document has no source labels"),
    (LabelGap.DOCUMENT_MISMATCH, "the document's source labels do not match"),
    (LabelGap.CHUNK_UNLABELLED, "a chunk of the document version lacks valid source labels"),
    (LabelGap.GRAPH_UNLABELLED, "a graph record cannot be labelled for this source"),
]


def _connection() -> Connection:
    return Connection(
        id=canary_source_id("employees"),
        tenant_id=TENANT_A,
        project_id=PROJECT_A,
        connection_id="employees",
        source_key=f"{PROJECT_A}/employees",
        source_type="localfile",
        name="employees",
    )


def _project(*, project_id: str = PROJECT_A, tenant_id: str = TENANT_A) -> Project:
    return Project(id=project_id, name="Project A", collection="canary_a", tenant_id=tenant_id)


def _error_for(gap: MappingGap | LabelGap) -> SourceMappingError | SourceLabelsInvalidError:
    if isinstance(gap, MappingGap):
        return SourceMappingError(gap)
    return SourceLabelsInvalidError(gap)


@dataclass(frozen=True)
class _Record:
    ownership_scope: GraphOwnershipScope
    source_scope_id: str | None
    placeholder: bool = False
    external: bool = False


def _rule_gl_outcome(record: _Record) -> dict[str, str] | LabelGap:
    try:
        return TECH_WRITER.for_record(
            ownership_scope=record.ownership_scope,
            source_scope_id=record.source_scope_id,
            placeholder=record.placeholder,
            external=record.external,
        )
    except SourceLabelsInvalidError as error:
        return error.gap


def _imported_roots(source: str) -> list[str]:
    roots: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.extend(alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.append("." if node.level else (node.module or "").partition(".")[0])
    return roots


def test_source_labels_for_returns_tenant_project_and_source_ids() -> None:
    """Kills a label taken from the wrong field.

    Covers the source label from ``connection_id`` or ``source_key`` instead of
    ``sources.id``, and the project label from the project's name or collection instead
    of its ID.
    """
    labels = source_labels_for(_connection(), _project())

    assert labels == SourceLabels("CANARY-TENANT-A", "canary-project-a", "src_canary_employees")


def test_source_labels_for_project_in_other_tenant_raises() -> None:
    """Kills the tenant comparison removed, so cross-tenant labels are stamped."""
    with pytest.raises(SourceMappingError) as raised:
        source_labels_for(_connection(), _project(tenant_id=TENANT_B))

    assert raised.value.gap is MappingGap.PROJECT_IN_OTHER_TENANT


def test_source_labels_for_missing_project_raises() -> None:
    """Kills the ``None`` check removed, which fails with ``AttributeError`` and no gap."""
    with pytest.raises(SourceMappingError) as raised:
        source_labels_for(_connection(), None)

    assert raised.value.gap is MappingGap.PROJECT_MISSING


def test_source_labels_for_project_of_another_connection_raises() -> None:
    """Kills the project ID check removed, which stamps another project of the same tenant."""
    with pytest.raises(SourceMappingError) as raised:
        source_labels_for(_connection(), _project(project_id=PROJECT_INTERNAL))

    assert raised.value.gap is MappingGap.PROJECT_MISSING


def test_mapping_and_label_errors_are_422_validation_errors_with_their_codes() -> None:
    """Kills an error outside ``HarborValidationError``, which a sync request would not answer 422."""
    assert issubclass(SourceMappingError, HarborValidationError)
    assert issubclass(SourceLabelsInvalidError, HarborValidationError)
    assert SourceMappingError.error_code == "source_mapping_invalid"
    assert SourceLabelsInvalidError.error_code == "source_labels_invalid"


@pytest.mark.parametrize(
    ("stage", "error", "expected"),
    [
        (
            "DiscoverSourceItems",
            SourceMappingError(MappingGap.PROJECT_IN_OTHER_TENANT),
            SafeFailure(
                FailureCategory.INVALID_CONFIGURATION,
                retryable=False,
                code="source_mapping_invalid",
            ),
        ),
        (
            "PublishVersion",
            SourceLabelsInvalidError(LabelGap.CHUNK_UNLABELLED),
            SafeFailure(
                FailureCategory.PUBLICATION_FAILURE,
                retryable=False,
                code="source_labels_invalid",
            ),
        ),
    ],
    ids=["mapping", "labels"],
)
def test_mapping_and_label_errors_are_non_retryable_with_their_codes(
    stage: str, error: Exception, expected: SafeFailure
) -> None:
    """Kills the ``_SIMPLE_FAILURES`` entries missing, so the errors retry as ``<stage>_<type>``."""
    assert IngestionFailureClassifier().classify(stage, error) == expected


@pytest.mark.parametrize(
    "safe_error_code", ["document_release_source_labels_invalid", "source_mapping_invalid"]
)
def test_label_codes_stay_retryable_by_retry_failures(safe_error_code: str) -> None:
    """Kills the codes added to ``_DETERMINISTIC_FAILURE_CODES``: in-flight documents stay stuck."""
    assert is_retryable_failure_code(safe_error_code)


def test_every_gap_has_a_pinned_message() -> None:
    """Kills a new gap added without a constant message, which would fail with ``KeyError``."""
    assert {gap for gap, _ in GAP_MESSAGES} == set(MappingGap) | set(LabelGap)


@pytest.mark.parametrize(("gap", "message"), GAP_MESSAGES, ids=[gap for gap, _ in GAP_MESSAGES])
def test_label_error_messages_carry_no_ids(gap: MappingGap | LabelGap, message: str) -> None:
    """Kills a message or detail that names a tenant, project, source or document."""
    error = _error_for(gap)

    assert str(error) == message
    assert error.details == {"gap": gap.value}
    assert error.gap is gap


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (_Record(GraphOwnershipScope.TENANT, None), TENANT_ONLY),
        (_Record(GraphOwnershipScope.DOCUMENT_VERSION, TECH_SCOPE), ALL_THREE),
        (_Record(GraphOwnershipScope.SOURCE_SCOPE, TECH_SCOPE), ALL_THREE),
        (_Record(GraphOwnershipScope.SOURCE_SCOPE, EMPLOYEES_SCOPE, placeholder=True), TENANT_ONLY),
        (
            _Record(GraphOwnershipScope.SOURCE_SCOPE, TECH_SCOPE, placeholder=True, external=True),
            TENANT_ONLY,
        ),
        (_Record(GraphOwnershipScope.SOURCE_SCOPE, TECH_SCOPE, placeholder=True), ALL_THREE),
        (_Record(GraphOwnershipScope.SOURCE_SCOPE, EMPLOYEES_SCOPE), LabelGap.GRAPH_UNLABELLED),
        (
            _Record(GraphOwnershipScope.SOURCE_SCOPE, None, placeholder=True),
            LabelGap.GRAPH_UNLABELLED,
        ),
        (
            _Record(GraphOwnershipScope.SOURCE_SCOPE, TECH_SCOPE.upper()),
            LabelGap.GRAPH_UNLABELLED,
        ),
        (_Record(GraphOwnershipScope.SOURCE_SCOPE, "scope-canary"), LabelGap.GRAPH_UNLABELLED),
        (_Record(GraphOwnershipScope.SOURCE_SCOPE, ""), LabelGap.GRAPH_UNLABELLED),
    ],
    ids=[
        "tenant-owned",
        "own-scope-version-owned",
        "own-scope-scope-owned",
        "other-scope-placeholder",
        "own-scope-external-stub",
        "own-scope-placeholder",
        "other-scope-non-placeholder",
        "non-tenant-without-scope",
        "scope-differing-only-in-case",
        "scope-prefix-of-own-scope",
        "empty-scope",
    ],
)
def test_graph_write_labels_follow_rule_gl(
    record: _Record, expected: dict[str, str] | LabelGap
) -> None:
    """Kills every record labelled with the writer's labels.

    A TECH document's stand-in for an EMPLOYEES item would then carry TECH's source. Also kills the
    ``source_scope_id is None`` refusal removed, which lets an unscoped placeholder through,
    and the own scope matched case-insensitively or by substring, which gives another
    scope's record all three labels. Also kills an external stub labelled as the writer's:
    every project that links the item writes the same stub, so the last one would own it.
    """
    assert _rule_gl_outcome(record) == expected


def test_labels_module_imports_only_the_standard_library() -> None:
    """Kills the rules moved into ``labels.py``, which pulls ``domain`` into every workflow sandbox."""
    roots = _imported_roots(inspect.getsource(labels_module))

    assert roots
    assert [root for root in roots if root not in sys.stdlib_module_names] == []


def test_tenant_index_must_be_a_metadata_index() -> None:
    """Kills the validator removed, which names a tenant index Qdrant never creates."""
    with pytest.raises(ValueError, match="tenant index"):
        VectorIndexSpec(index_name="e", dimension=3, metadata_indexes=["a"], tenant_index="b")


def test_tenant_index_defaults_to_none_and_accepts_a_metadata_index() -> None:
    """Kills a validator that refuses every tenant index, or a default other than ``None``."""
    assert VectorIndexSpec(index_name="e", dimension=3).tenant_index is None
    spec = VectorIndexSpec(index_name="e", dimension=3, metadata_indexes=["a"], tenant_index="a")
    assert spec.tenant_index == "a"
