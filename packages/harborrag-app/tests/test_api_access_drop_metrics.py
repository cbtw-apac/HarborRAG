"""The API's own ``/metrics`` page shows the drops the access final check makes."""

from __future__ import annotations

import pytest

from harborrag_app.api.metrics import ApiMetrics
from harborrag_engine.security import NO_OPERATION, DropReason
from harborrag_runtime.observability.model import IngestionTelemetry

pytestmark = [pytest.mark.unit, pytest.mark.acl]

DROPS = "harborrag_access_final_check_dropped_total"


def test_a_search_drop_reaches_the_page_prometheus_scrapes() -> None:
    """A drop retrieval counts is on the API's page, with no OpenTelemetry export configured.

    Kills: the drops counted only on OpenTelemetry or in retrieval's own registry. Prometheus
    reads neither by default, so the drift alert could never fire.
    """
    labels = {"reason": DropReason.OUT_OF_SCOPE.value, "operation": NO_OPERATION}
    api = ApiMetrics(version="test")
    before = api.registry.get_sample_value(DROPS, labels) or 0.0

    IngestionTelemetry().record_final_check_drops({DropReason.OUT_OF_SCOPE: 2})

    assert api.registry.get_sample_value(DROPS, labels) == before + 2
    assert DROPS.encode() in api.render()
