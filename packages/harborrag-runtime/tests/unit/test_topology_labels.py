"""Topology jobs and audits use the labels stored on the build's document."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from topology_service_support import LABELS, Harness

from harborrag_core.ingestion.labels import SourceLabels
from harborrag_runtime.topology import maintenance

pytestmark = [pytest.mark.unit, pytest.mark.acl]


@pytest.mark.asyncio
async def test_topology_build_passes_document_labels_to_write_and_verify(tmp_path):
    """The projection is written and verified with the labels stored on the document.

    Mutant killed: ``write`` or ``verify`` given labels other than the document's, such
    as none or another document's.
    """
    async with Harness(tmp_path) as h:
        await h.publish()

        result = await h.service.run_once("DEFAULT")

    assert result.state == "accepted"
    assert h.graph.write_labels == [LABELS]
    assert h.graph.verify_labels == [LABELS]


@pytest.mark.asyncio
async def test_topology_job_of_an_unlabelled_document_fails_with_source_labels_invalid(tmp_path):
    """A job whose document has no stored labels fails before extraction or projection.

    Mutants killed: the label lookup moved after extraction, which spends model budget on
    a document that cannot be projected, and the failure recorded under the exception's
    class name instead of the ``source_labels_invalid`` code.
    """
    async with Harness(tmp_path) as h:
        h.document_labels = None
        await h.publish()

        result = await h.service.run_once("DEFAULT")
        job = await h.control.topology.get_job("DEFAULT", result.job_id)

    assert (result.state, result.error_code) == ("failed", "source_labels_invalid")
    assert job is not None and job.error_code == "source_labels_invalid"
    assert h.model.calls == 0
    assert not h.graph.write_labels and not h.graph.builds


@pytest.mark.asyncio
async def test_audit_of_a_build_whose_document_lost_its_labels_reports_source_labels_invalid(
    tmp_path, monkeypatch
):
    """An audit reports a build of an unlabelled document with the job path's failure code.

    Mutant killed: the audit reporting the exception's class name
    (``SourceLabelsInvalidError``) instead of the ``source_labels_invalid`` code a failed
    job records.
    """

    async def no_labels(document_ids: Sequence[str]) -> dict[str, SourceLabels]:
        """Report every document as unlabelled."""
        return {}

    async with Harness(tmp_path) as h:
        await h.publish()
        result = await h.service.run_once("DEFAULT")
        monkeypatch.setattr(h.control.document_versions, "document_labels", no_labels)

        @asynccontextmanager
        async def runtime(_settings: object, *, provision_graph: bool) -> AsyncIterator[object]:
            """Serve the harness's stores as the topology runtime."""
            yield SimpleNamespace(control=h.control, projection=h.graph)

        monkeypatch.setattr(maintenance, "connect_topology_runtime", runtime)

        report = await maintenance.audit(None, "DEFAULT")

    assert report["builds"] == [
        {
            "build_id": result.build_id,
            "verified": False,
            "error_code": "source_labels_invalid",
            "eligible": True,
        }
    ]
