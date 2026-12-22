"""Source ingestion lifecycle behavior."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest

from harborrag_adapters.repositories import HarborStorageValidationError
from harborrag_adapters.repositories.errors import StorageErrorContext
from harborrag_core.chunking import RelationType
from harborrag_core.ingestion import (
    BindingKind,
    IngestionTaskState,
)
from harborrag_core.ingestion.connector_contracts import ConnectorSkip
from harborrag_core.storage import StorageFamily
from harborrag_engine.ingestion.release.service import DocumentReleaseService
from harborrag_engine.ingestion.source.models import DISCOVERY_SKIPS_KEY
from harborrag_engine.ingestion.source.tasks import source_scan_id
from harborrag_runtime.errors import RuntimeConfigurationError
from harborrag_runtime.ingestion import SourceIngestionService

from ...fixtures.connectors import DescriptorConnector
from ...fixtures.release import (
    build_control_plane,
    build_dependencies,
    build_relation_repair_service,
    build_release_resources,
    build_release_service,
    source_request,
)

pytestmark = pytest.mark.unit


def _event(caplog: pytest.LogCaptureFixture, event: str) -> logging.LogRecord:
    """Return the one captured record of ``event``, with no dropped fields."""
    records = [record for record in caplog.records if record.__dict__.get("event") == event]
    assert len(records) == 1
    assert "dropped_fields" not in records[0].__dict__
    return records[0]


class _SkippingConnector(DescriptorConnector):
    """A connector whose discovery left one file out for its extension."""

    @property
    def skipped(self) -> tuple[ConnectorSkip, ...]:
        """The file the extension filters dropped."""
        return (
            ConnectorSkip(
                path="notes.txt",
                reason="unsupported_extension",
                detail="extension '.txt' is not allowed",
            ),
        )


@pytest.mark.asyncio
async def test_source_scan_dispatches_root_and_attachment_as_documents(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    connector = DescriptorConnector()
    async with control, resources.store:
        dependencies = build_dependencies(resources)
        document_service = DocumentReleaseService(dependencies)
        await document_service.provision(tenant_id="default")
        service = SourceIngestionService(
            control=control,
            documents=document_service,
            relations=build_relation_repair_service(resources, dependencies),
        )

        with caplog.at_level(logging.INFO, logger="harborrag.runtime.ingestion.source"):
            outcome = await service.ingest(
                source_request("task-1"),
                connector,
            )

        root = await control.source_scans.source_item(
            source_scope_id="docs",
            source_item_id="docs/worker.txt",
        )
        attachment = await control.source_scans.source_item(
            source_scope_id="docs",
            source_item_id="docs/worker.txt/attachments/a1",
        )
        assert outcome.discovered == 2
        assert outcome.published == 2
        assert outcome.failed == 0
        assert outcome.status == IngestionTaskState.COMPLETED
        assert root is not None
        assert root.source_identity.binding.kind == BindingKind.ROOT
        assert attachment is not None
        assert attachment.source_identity.binding.kind == BindingKind.ATTACHMENT
        assert any(
            relation.relation_type == RelationType.HAS_ATTACHMENT
            for relation in resources.graph.relations.values()
        )
        assert _event(caplog, "ingestion.source_started").__dict__["task_id"] == "task-1"
        dispatched = _event(caplog, "ingestion.dispatch_completed")
        assert (dispatched.__dict__["task_id"], dispatched.__dict__["published_count"]) == (
            "task-1",
            2,
        )
        completed = _event(caplog, "ingestion.source_completed")
        assert completed.levelno == logging.INFO
        assert completed.__dict__["task_id"] == "task-1"
        assert completed.__dict__["status"] == IngestionTaskState.COMPLETED.value


@pytest.mark.asyncio
async def test_finalization_logs_the_skips_as_reason_count_pairs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )

        with caplog.at_level(
            logging.INFO, logger="harborrag.runtime.ingestion.source_finalization"
        ):
            await service.ingest(source_request("task-skips"), _SkippingConnector())

    completed = _event(caplog, "ingestion.finalization_completed")
    assert completed.__dict__["skipped_count"] == 1
    assert completed.__dict__["skipped_reason"] == "unsupported_extension:1"


@pytest.mark.asyncio
async def test_document_failures_mark_the_source_outcome_failed(
    tmp_path: Path,
) -> None:
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    resources.graph.fail_writes = True
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )

        outcome = await service.ingest(
            source_request("task-document-failure"),
            DescriptorConnector(),
        )

        task = await control.tasks.get("task-document-failure")
        assert outcome.failed == outcome.discovered
        assert outcome.status == IngestionTaskState.FAILED
        assert task is not None
        assert task.status == IngestionTaskState.FAILED


@pytest.mark.asyncio
async def test_parse_failure_is_recorded_with_stage_and_non_retryable_code(
    tmp_path: Path,
) -> None:
    from harborrag_adapters.parsers.errors import ParseError

    from ...fixtures.connectors import TextParser

    class RejectingParser(TextParser):
        def parse(self, raw):
            raise ParseError("bad")

    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    resources.parser = RejectingParser()
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )

        await service.ingest(source_request("task-parse"), DescriptorConnector())

        results = await control.tasks.document_results("task-parse")
        assert results
        for result in results:
            assert result.status == "failed"
            assert result.result["failure_stage"] == "ParseAndNormalize"
            assert "parser_rejected_document" in str(result.result["safe_error_code"])
            assert result.result["retryable"] is False
            assert "bad" not in str(result.result)


@pytest.mark.asyncio
async def test_mixed_document_results_mark_the_source_outcome_partial(
    tmp_path: Path,
) -> None:
    class FailingAttachmentConnector(DescriptorConnector):
        def load(self, record):
            if record.metadata.get("binding_kind") == "ATTACHMENT":
                raise ValueError("intentional attachment failure")
            return super().load(record)

    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )

        outcome = await service.ingest(
            source_request("task-partial"),
            FailingAttachmentConnector(),
        )

        task = await control.tasks.get("task-partial")
        results = await control.tasks.document_results("task-partial")
        assert outcome.published == 1
        assert outcome.failed == 1
        assert outcome.status == IngestionTaskState.PARTIAL
        assert task is not None
        assert task.status == IngestionTaskState.PARTIAL
        assert {result.status for result in results} == {"published", "failed"}


@pytest.mark.asyncio
async def test_graceful_cancellation_converges_task_state(
    tmp_path: Path,
) -> None:
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )
        await service.discover(source_request("task-cancel"), DescriptorConnector())
        discovered = await control.tasks.get("task-cancel")
        assert discovered is not None and discovered.summary["discovered"]

        await service.cancel("task-cancel")
        await service.cancel("task-cancel")

        task = await control.tasks.get("task-cancel")
        assert task is not None
        assert task.status == IngestionTaskState.CANCELLED
        assert task.summary == {
            **discovered.summary,
            "skipped": 0,
            "skipped_by_reason": {},
            DISCOVERY_SKIPS_KEY: {},
            "cancelled_at_safe_boundary": True,
        }


@pytest.mark.asyncio
async def test_cancellation_during_discovery_releases_the_scan(tmp_path: Path) -> None:
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )
        request = source_request("task-cancel")
        await service.begin_discovery(request)
        assert await control.source_scans.has_running_scan(request.source_scope_id) is True

        await service.cancel("task-cancel")

        assert await control.source_scans.has_running_scan(request.source_scope_id) is False
        task = await control.tasks.get("task-cancel")
        assert task is not None
        assert task.status == IngestionTaskState.CANCELLED


@pytest.mark.asyncio
async def test_direct_source_ingestion_persists_terminal_discovery_failure(
    tmp_path: Path,
) -> None:
    class FailingConnector(DescriptorConnector):
        def discover(self, query):
            del query
            raise ConnectionError("provider unavailable")

    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )

        with pytest.raises(ConnectionError, match="provider unavailable"):
            await service.ingest(
                source_request("task-failed-discovery"),
                FailingConnector(),
            )

        task = await control.tasks.get("task-failed-discovery")
        assert task is not None
        assert task.status == IngestionTaskState.FAILED
        assert task.summary == {
            "failed_stage": "discovery",
            "error_code": "discovery_connectionerror",
        }
        next_scan = await control.source_scans.start("docs")
        assert next_scan != source_scan_id("task-failed-discovery")


@pytest.mark.asyncio
async def test_direct_ingestion_cancelled_during_discovery_releases_task_and_scan(
    tmp_path: Path,
) -> None:
    class InterruptedConnector(DescriptorConnector):
        """Ctrl-C during an inline ingestion leaves no scan stuck in STARTED.

        Ctrl-C on `harborrag ingestions start --inline` reaches the run as CancelledError, which an
        `except Exception` never sees; the scan must not stay STARTED and block the scope.
        """

        def discover(self, query):
            del query
            raise asyncio.CancelledError

    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )
        request = source_request("task-interrupted-discovery")

        with pytest.raises(asyncio.CancelledError):
            await service.ingest(request, InterruptedConnector())

        task = await control.tasks.get("task-interrupted-discovery")
        assert task is not None
        assert task.status == IngestionTaskState.CANCELLED
        assert await control.source_scans.has_running_scan(request.source_scope_id) is False


@pytest.mark.asyncio
async def test_direct_ingestion_cancelled_during_dispatch_converges_task_state(
    tmp_path: Path,
) -> None:
    class InterruptedConnector(DescriptorConnector):
        def load(self, record):
            del record
            raise asyncio.CancelledError

    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )

        with pytest.raises(asyncio.CancelledError):
            await service.ingest(
                source_request("task-interrupted-dispatch"), InterruptedConnector()
            )

        task = await control.tasks.get("task-interrupted-dispatch")
        assert task is not None
        assert task.status == IngestionTaskState.CANCELLED


@pytest.mark.asyncio
async def test_direct_ingestion_persists_a_failure_that_escapes_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )

        async def broken_dispatch(*args, **kwargs):
            del args, kwargs
            raise RuntimeError("control plane write failed")

        monkeypatch.setattr(service, "_dispatch", broken_dispatch)

        with pytest.raises(RuntimeError, match="control plane write failed"):
            await service.ingest(source_request("task-failed-dispatch"), _SkippingConnector())

        task = await control.tasks.get("task-failed-dispatch")
        assert task is not None
        assert task.status == IngestionTaskState.FAILED
        assert task.summary == {
            "failed_stage": "dispatch",
            "error_code": "dispatch_runtimeerror",
            DISCOVERY_SKIPS_KEY: {"unsupported_extension": 1},
        }


@pytest.mark.asyncio
async def test_a_failure_to_persist_the_failure_does_not_mask_the_original_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With the control DB down, the run's own error is still the one raised."""
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )

        async def broken_dispatch(*args, **kwargs):
            del args, kwargs
            raise RuntimeError("dispatch exploded")

        async def control_db_down(*args, **kwargs):
            del args, kwargs
            raise ConnectionError("control database unreachable")

        monkeypatch.setattr(service, "_dispatch", broken_dispatch)
        monkeypatch.setattr(service, "fail", control_db_down)

        with (
            caplog.at_level(logging.ERROR, logger="harborrag.runtime.ingestion.source"),
            pytest.raises(RuntimeError, match="dispatch exploded"),
        ):
            await service.ingest(source_request("task-fail-unpersisted"), DescriptorConnector())

    failed = _event(caplog, "ingestion.source_failed")
    assert (failed.levelno, failed.exc_info) == (logging.ERROR, None)
    assert (failed.__dict__["stage"], failed.__dict__["error_type"]) == ("dispatch", "RuntimeError")
    persisted = _event(caplog, "ingestion.source_failure_record_failed")
    assert persisted.levelno == logging.ERROR
    assert persisted.exc_info is not None
    assert persisted.exc_info[0] is ConnectionError
    assert "control database unreachable" not in persisted.getMessage()


@pytest.mark.asyncio
async def test_retried_discovery_reuses_its_open_scan(
    tmp_path: Path,
) -> None:
    class FailOnceConnector(DescriptorConnector):
        def __init__(self) -> None:
            super().__init__()
            self.discovery_attempts = 0

        def discover(self, query):
            self.discovery_attempts += 1
            if self.discovery_attempts == 1:
                raise ConnectionError("provider unavailable")
            return super().discover(query)

    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    connector = FailOnceConnector()
    request = source_request("task-retried-discovery")
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )

        with pytest.raises(ConnectionError, match="provider unavailable"):
            await service.prepare_discovery(request, connector)
        recovered = await service.prepare_discovery(request, connector)
        await service.complete_discovery(recovered.scan_id)

        assert recovered.scan_id == source_scan_id(request.task_id)
        assert len(recovered.planned) == 2
        assert connector.discovery_attempts == 2


@pytest.mark.asyncio
async def test_finalization_failure_preserves_discovery_and_dispatch_counts(
    tmp_path: Path,
) -> None:
    class FailingRelationRepair:
        async def repair(self, planned, *, tenant_id):
            del planned, tenant_id
            raise RuntimeError("repair unavailable")

    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
            relations=FailingRelationRepair(),  # type: ignore[arg-type]  # only repair() is called
        )

        with pytest.raises(RuntimeError, match="repair unavailable"):
            await service.ingest(
                source_request("task-failed-finalization"),
                _SkippingConnector(),
            )

        task = await control.tasks.get("task-failed-finalization")
        assert task is not None
        assert task.status == IngestionTaskState.FAILED
        assert task.summary["failed_stage"] == "relation_repair"
        assert task.summary["discovered"] == 2
        assert task.summary["admitted"] == 2
        assert task.summary["published"] == 2
        assert task.summary[DISCOVERY_SKIPS_KEY] == {"unsupported_extension": 1}


@pytest.mark.asyncio
async def test_inline_tasks_are_never_outbox_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inline run's PENDING task never looks like an unsubmitted durable run.

    The run creates its task in-process. If it stops before RUNNING, the API
    outbox must not submit the row again.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )
        original = control.tasks.transition

        async def refuse_running(task_id, target, **kwargs):
            if target is IngestionTaskState.RUNNING:
                raise RuntimeError("control plane went away")
            return await original(task_id, target, **kwargs)

        monkeypatch.setattr(control.tasks, "transition", refuse_running)

        with pytest.raises(RuntimeError, match="control plane went away"):
            await service.begin_discovery(source_request("task-inline-pending"))

        task = await control.tasks.get("task-inline-pending")
        assert task is not None
        assert task.status == IngestionTaskState.PENDING
        pending = await control.tasks.pending_submissions()
        assert task.task_id not in {item.task_id for item in pending}


@pytest.mark.asyncio
async def test_vector_schema_mismatch_is_a_readable_provision_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )

        async def mismatched(spec, *, context):
            del spec, context
            raise HarborStorageValidationError(
                "index 'evidence' already exists with another vector schema "
                "(existing_dimension=5, configured_dimension=3) hunter2",
                context=StorageErrorContext(
                    family=StorageFamily.VECTOR,
                    backend="qdrant",
                    instance_name="default",
                    operation="ensure_index",
                    resource_name="evidence",
                    metadata={"existing_dimension": 5, "configured_dimension": 3},
                ),
            )

        monkeypatch.setattr(resources.vectors, "ensure_index", mismatched)

        with pytest.raises(RuntimeConfigurationError) as caught:
            await service.ingest(source_request("task-schema-mismatch"), DescriptorConnector())

        message = str(caught.value)
        assert "existing dimension 5" in message
        assert "configured dimension 3" in message
        assert "hunter2" not in message
        assert isinstance(caught.value.__cause__, HarborStorageValidationError)
        task = await control.tasks.get("task-schema-mismatch")
        assert task is not None
        assert task.status == IngestionTaskState.FAILED
        assert task.summary["failed_stage"] == "provision"


@pytest.mark.asyncio
async def test_other_provision_validation_errors_propagate_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the ``ensure_index`` schema mismatch becomes a configuration error.

    Other validation failures, such as an invalid tenant or index name, keep
    their type.
    """
    control = build_control_plane(tmp_path)
    resources = build_release_resources(control)
    async with control, resources.store:
        service = SourceIngestionService(
            control=control,
            documents=build_release_service(resources),
        )
        invalid_name = HarborStorageValidationError(
            "Qdrant tenant name must use 1-128 ASCII letters, digits, '.', '_' or '-'",
            context=StorageErrorContext(
                family=StorageFamily.VECTOR,
                backend="qdrant",
                instance_name="default",
                operation="collection_name",
                resource_name="evidence",
            ),
        )

        async def rejected(spec, *, context):
            del spec, context
            raise invalid_name

        monkeypatch.setattr(resources.vectors, "ensure_index", rejected)

        with pytest.raises(HarborStorageValidationError) as caught:
            await service.ingest(source_request("task-invalid-name"), DescriptorConnector())

        assert caught.value is invalid_name
        task = await control.tasks.get("task-invalid-name")
        assert task is not None
        assert task.status == IngestionTaskState.FAILED
        assert task.summary["failed_stage"] == "discovery"
