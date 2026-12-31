"""Shared discovery-time skip reporting, used by any connector that admits items one by one.

Log entries carry only IDs, reason codes and counts, never an item's path, URL, file
name or page title, because any of those can hold a person's name. ``ConnectorSkip``
records keep the item's location as data for the caller instead.
"""

from __future__ import annotations

import logging
from collections import Counter

from harborrag_core.ingestion.connector_contracts import ConnectorSkip
from harborrag_core.observability.log_events import log_event

_DEFAULT_LOGGER = logging.getLogger("harborrag.adapters.connectors")
_DEFAULT_EVENT_NAME = "connector.item_skipped"


class ConnectorSkipRecorder:
    """Collect the items one discovery traversal skipped, and log each by ID.

    Args:
        run_id: Run ID that tags every skip log entry. The connector may
            rebind it later.
        logger_: Logger the skip event is emitted on, the shared one by default.
        event_name: Event name the skip is logged under, so a provider that
            already ships a dashboard or alert on its own event name keeps it.

    Attributes:
        run_id: Run tag for skip log entries.
    """

    def __init__(
        self,
        run_id: str | None = None,
        *,
        logger_: logging.Logger | None = None,
        event_name: str = _DEFAULT_EVENT_NAME,
    ) -> None:
        self.run_id = run_id
        self._logger = logger_ or _DEFAULT_LOGGER
        self._event_name = event_name
        self._skips: dict[tuple[str, str], ConnectorSkip] = {}

    @property
    def skipped(self) -> tuple[ConnectorSkip, ...]:
        """Skips in the order they were recorded."""
        return tuple(self._skips.values())

    def counts_by_reason(self) -> dict[str, int]:
        """Return how many items were skipped for each reason."""
        return dict(Counter(skip.reason for skip in self._skips.values()))

    def reset(self) -> None:
        """Forget skips from a previous traversal."""
        self._skips.clear()

    def record(
        self,
        reason: str,
        detail: str,
        *,
        item_id: str | None = None,
        url: str | None = None,
        path: str | None = None,
    ) -> None:
        """Record one skip and log its reason and item ID.

        Recording the same item and reason again does nothing.

        Args:
            reason: Skip reason code.
            detail: Why the item was skipped, kept on the ``ConnectorSkip`` only.
            item_id: Provider ID of the item, if known.
            url: The item's URL, kept on the ``ConnectorSkip`` only.
            path: The item's path, or another display identity, kept on the
                ``ConnectorSkip`` only.
        """
        identity = item_id or url or path or detail
        key = (identity, reason)
        if key in self._skips:
            return
        self._skips[key] = ConnectorSkip(
            path=path or url or item_id or "",
            reason=reason,
            detail=detail,
            item_id=item_id,
            url=url,
        )
        log_event(
            self._logger,
            self._event_name,
            level=logging.WARNING,
            run_id=self.run_id,
            skip_reason=reason,
            item_id=item_id,
        )
