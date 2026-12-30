"""Graph builders write only records of their own scope, placeholders or tenant records.

Rule GL labels an own-scope record with all three labels, a tenant-owned record or a
placeholder for another scope with the tenant label only, and refuses anything else. These
cases prove that no build, relation repair's included, produces the refused case.
"""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from harborrag_core.domain.document import DocumentRelation
from harborrag_core.ingestion import GraphOwnershipScope
from harborrag_engine.ingestion import GraphDocumentTarget, GraphProjectionBatch

from .graph_convergence_helpers import project

pytestmark = [pytest.mark.unit, pytest.mark.acl]

OWN_SCOPE = "scope-a"
OTHER_SCOPE = "scope-b"

_SPACE = {"space_id": "space-1", "space_key": "ENG"}
_CONNECTOR_CASES: Mapping[str, tuple[str, dict[str, object], str]] = {
    "confluence page": ("confluence", {**_SPACE, "page_id": "77"}, "confluence://ENG/77"),
    "confluence attachment": (
        "confluence",
        {
            **_SPACE,
            "binding_kind": "ATTACHMENT",
            "page_id": "att-9",
            "parent_source_item_id": "confluence://ENG/77",
        },
        "confluence://ENG/77/attachments/att-9",
    ),
    "confluence attachment without space": (
        "confluence",
        {"binding_kind": "ATTACHMENT", "parent_source_item_id": "confluence://ENG/77"},
        "confluence://ENG/77/attachments/att-9",
    ),
    "jira issue with a parent in another project": (
        "jira",
        {"project_key": "ENG", "issue_key": "ENG-2", "parent": {"key": "OPS-9"}},
        "jira://ENG/ENG-2",
    ),
    "jira attachment": (
        "jira",
        {
            "attachment_id": "55",
            "binding_kind": "ATTACHMENT",
            "parent_source_item_id": "jira://ENG/ENG-1",
        },
        "jira://ENG/ENG-1/attachments/55",
    ),
    "github file": (
        "github",
        {"owner": "acme", "repo": "core", "relative_path": "a/b.md"},
        "a/b.md",
    ),
    "sharepoint file": (
        "sharepoint",
        {
            "site_id": "site-1",
            "drive_id": "drive-1",
            "item_id": "file-2",
            "parent": {"id": "folder-9", "path": "/drives/drive-1/root:/Policies/Security"},
        },
        "sharepoint://site-1/drive-1/file-2",
    ),
    "local file": ("local", {"relative_path": "docs/guide.md"}, "docs/guide.md"),
}


def _links(*target_ids: str) -> list[DocumentRelation]:
    """Return one ``links_to`` relation to each target."""
    return [
        DocumentRelation(predicate="links_to", target_id=target_id, target_type="document")
        for target_id in target_ids
    ]


def _resolved_in_other_scope(source_item_id: str) -> GraphDocumentTarget:
    """Return a published link target that another source scope owns."""
    return GraphDocumentTarget(
        source_item_id=source_item_id,
        document_id=f"document:{source_item_id}",
        document_version_id=f"version:{source_item_id}",
        source_scope_id=OTHER_SCOPE,
    )


def _cross_scope_builds() -> dict[str, GraphProjectionBatch]:
    """Return builds whose links reach items of another scope, resolved or not."""
    resolved = {
        target: _resolved_in_other_scope(target)
        for target in ("confluence://OPS/88", "jira://OPS/OPS-4")
    }
    return {
        "release with resolved targets in another scope": project(
            "jira",
            {"project_key": "ENG", "issue_key": "ENG-3"},
            source_item_id="jira://ENG/ENG-3",
            relations=_links(*resolved),
            resolved_targets=resolved,
            source_scope_id=OWN_SCOPE,
        ),
        "relation repair with resolved and unresolved targets": project(
            "jira",
            {"project_key": "ENG", "issue_key": "ENG-3"},
            source_item_id="jira://ENG/ENG-3",
            relations=_links(*resolved, "jira://OPS/OPS-404", "confluence://OPS/404"),
            resolved_targets=resolved,
            external_stubs=True,
            source_scope_id=OWN_SCOPE,
        ),
    }


def _refused_records(graph: GraphProjectionBatch) -> list[str]:
    """Return the records rule GL would refuse: another scope's, and not placeholders."""
    nodes = [
        node.node_key
        for node in graph.nodes
        if node.ownership_scope is not GraphOwnershipScope.TENANT
        and node.attributes.get("placeholder") is not True
        and node.source_scope_id != OWN_SCOPE
    ]
    relations = [
        relation.relation_id
        for relation in graph.relations
        if relation.ownership_scope is not GraphOwnershipScope.TENANT
        and relation.source_scope_id != OWN_SCOPE
    ]
    return [*nodes, *relations]


def test_graph_builders_write_only_own_scope_or_placeholder_records() -> None:
    """Every record that is neither tenant-owned nor a placeholder has the writer's scope.

    Kills the mutant where ``SourceRelationProjector._resolved`` builds the far end of a
    link without the placeholder attribute: that node belongs to another scope, so rule GL
    would refuse the whole write.
    """
    builds = {
        name: project(connector, extra, source_item_id=item, source_scope_id=OWN_SCOPE)
        for name, (connector, extra, item) in _CONNECTOR_CASES.items()
    }
    builds.update(_cross_scope_builds())

    refused = {
        name: records for name, graph in builds.items() if (records := _refused_records(graph))
    }

    assert refused == {}
    for name in _cross_scope_builds():
        assert any(node.source_scope_id == OTHER_SCOPE for node in builds[name].nodes), name
    repair = builds["relation repair with resolved and unresolved targets"]
    assert any(node.attributes.get("external") is True for node in repair.nodes)
