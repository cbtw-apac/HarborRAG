"""Access decision telemetry: decision counts, context lookup time, drops, the log and the span.

Records IDs, counts, codes and durations only, never grants, group IDs, queries, document
text, a raw key or an exception's text. Instruments come from the global OpenTelemetry
meter, so they record nothing until export is configured. Drops are counted on the
Prometheus counter ``FINAL_CHECK_DROPS`` as well, which the API serves on ``/metrics``, so
the drift alert works without a collector. Prometheus drops the API's copy that comes
through the collector, so no drop counts twice. The collector turns an OTel name
into a Prometheus name by replacing ``.`` with ``_``, adding ``_seconds`` for unit ``s``
and ``_total`` to a counter, which gives the series the dashboards and alerts query:

- ``harborrag.access.decisions`` (counter; ``decision``, ``transport``, ``operation``)
  is ``harborrag_access_decisions_total``.
- ``harborrag.access.context.duration`` (histogram in ``s``; ``cache``) is
  ``harborrag_access_context_duration_seconds``.
- ``harborrag.access.final_check.dropped`` (counter; ``reason``, ``operation``) is
  ``harborrag_access_final_check_dropped_total``.

Each decision is also one ``access.decision`` event on the ``harborrag.access`` logger,
at WARNING when the access engine could not answer and at INFO otherwise. Its fields are
``key_id``, ``caller_kind``, ``caller_id``, ``tenant_id``, ``project_id``,
``transport_kind``, ``operation``, ``decision_code``, ``grants_count``,
``candidates_before_count`` (checked candidates: those the final checks kept plus those
they dropped), ``candidates_after_count`` (those kept), ``dropped_count``,
``dropped_reason`` (sorted ``reason:count`` pairs) and ``duration_ms``.

Typical usage example:

    service = AccessService(reader, options, telemetry=shared_access_telemetry())
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from functools import cache
from typing import Final

from opentelemetry import metrics, trace
from prometheus_client import Counter

from harborrag_core.observability.log_events import log_event
from harborrag_core.schemas.ids import ApiKeyId
from harborrag_engine.security import AccessDecision, ContextCache, DecisionRecord, DropReason

ACCESS_LOGGER = "harborrag.access"
"""Logger of the decision log, and name of the meter the instruments live on."""

DECISION_EVENT = "access.decision"
"""Event name of the one log record each access decision writes."""

KEY_ID_ATTRIBUTE = "harborrag.access.key_id"
"""Span attribute that carries the verified key's ID, the only access detail on a span."""

FINAL_CHECK_DROPS: Final = Counter(
    "harborrag_access_final_check_dropped_total",
    "Search candidates the access final check dropped, by reason and operation.",
    ("reason", "operation"),
    registry=None,
)
"""The process's drop counter. It belongs to no registry: whatever serves ``/metrics`` adds it."""

_CONTEXT_DURATION_BUCKETS_SECONDS = (
    0.0005,
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.0,
)
_MILLISECONDS_PER_SECOND = 1_000


class RuntimeAccessTelemetry:
    """AccessTelemetry backed by OpenTelemetry meters, the decision log and the current span.

    Args:
        meter: Meter for the instruments. The global ``harborrag.access`` meter when omitted.
        logger: Logger of the decision log. The ``harborrag.access`` logger when omitted.
    """

    def __init__(
        self, *, meter: metrics.Meter | None = None, logger: logging.Logger | None = None
    ) -> None:
        meter = meter or metrics.get_meter(ACCESS_LOGGER)
        self._logger = logger or logging.getLogger(ACCESS_LOGGER)
        self._decisions = meter.create_counter(
            "harborrag.access.decisions",
            unit="1",
            description="Access decisions of protected requests.",
        )
        self._context_duration = meter.create_histogram(
            "harborrag.access.context.duration",
            unit="s",
            description="Time to look up a caller's access context, from the cache or the store.",
            explicit_bucket_boundaries_advisory=_CONTEXT_DURATION_BUCKETS_SECONDS,
        )
        self._dropped = meter.create_counter(
            "harborrag.access.final_check.dropped",
            unit="1",
            description="Search candidates the access final check dropped.",
        )

    def caller_identified(self, key_id: ApiKeyId) -> None:
        """Put the verified key's ID on the current span.

        Args:
            key_id: The key the request presented, never the key itself.
        """
        trace.get_current_span().set_attribute(KEY_ID_ATTRIBUTE, str(key_id))

    def record_decision(self, record: DecisionRecord) -> None:
        """Count the decision and write its log event.

        Args:
            record: The decision of one protected request.
        """
        self._decisions.add(
            1,
            {
                "decision": record.decision.value,
                "transport": record.transport.value,
                "operation": record.operation,
            },
        )
        log_event(
            self._logger,
            DECISION_EVENT,
            level=_decision_level(record.decision),
            key_id=record.key_id,
            caller_kind=record.caller_kind,
            caller_id=record.caller_id,
            tenant_id=record.tenant_id,
            project_id=record.project_id,
            transport_kind=record.transport,
            operation=record.operation,
            decision_code=record.decision,
            grants_count=record.grants_count,
            candidates_before_count=record.candidates_before_count,
            candidates_after_count=record.candidates_after_count,
            dropped_count=sum(_occurred(record.dropped).values()),
            dropped_reason=_reason_counts(record.dropped),
            duration_ms=round(record.duration_seconds * _MILLISECONDS_PER_SECOND, 3),
        )

    def record_context_lookup(self, *, cache: ContextCache, seconds: float) -> None:
        """Time one lookup of a caller's access context.

        Args:
            cache: Whether the cache served the context.
            seconds: How long the lookup took.
        """
        self._context_duration.record(max(0.0, seconds), {"cache": cache.value})

    def record_final_check_drops(
        self, dropped: Mapping[DropReason, int], *, operation: str
    ) -> None:
        """Count one search's final-check drops, one series per reason.

        Args:
            dropped: Candidates the final check dropped, per reason.
            operation: The operation the search ran in, or ``none`` outside one.
        """
        for reason, count in _occurred(dropped).items():
            self._dropped.add(count, {"reason": reason.value, "operation": operation})
            FINAL_CHECK_DROPS.labels(reason=reason.value, operation=operation).inc(count)


@cache
def shared_access_telemetry() -> RuntimeAccessTelemetry:
    """Return the process's access telemetry, created on first use."""
    return RuntimeAccessTelemetry()


def _decision_level(decision: AccessDecision) -> int:
    """Return WARNING when the access engine could not answer, else INFO."""
    return logging.WARNING if decision is AccessDecision.UNAVAILABLE else logging.INFO


def _occurred(dropped: Mapping[DropReason, int]) -> dict[DropReason, int]:
    """Return the reasons that dropped at least one candidate, sorted by reason."""
    return {reason: count for reason, count in sorted(dropped.items()) if count > 0}


def _reason_counts(dropped: Mapping[DropReason, int]) -> str:
    """Render drops as comma-separated ``reason:count`` pairs for a log field."""
    return ",".join(f"{reason.value}:{count}" for reason, count in _occurred(dropped).items())
