"""Discovery-time skip reporting for attachments an AttachmentSourceGateway did not admit.

   An unadmitted attachment never becomes a document, so without this it vanishes from a
   run with no trace: ``counters.skipped`` stays at 0 and no reason is reported, even
   though the attachment was deliberately left out by ``allowed_extensions`` or another
   admission rule. Mirrors ``LocalSkipReport`` so attachment skips are counted and reported
   through the same discovery-skip mechanism every other connector already uses.
   """

from __future__ import annotations

import logging
from collections.abc import Iterator

from harborrag_core.ingestion.connector_contracts import ConnectorSkip

from .sources import AttachmentSourceDescriptor

logger = logging.getLogger("harborrag.adapters.connectors.attachments")

_UNADMITTED = "attachment_rejected"


class AttachmentSkipReport:
    """Accumulates the attachments a connector's discovery left out, with why.

    Args:
        run_id: Run ID that tags every skip warning. The connector may rebind it.
    """

    def __init__(self, run_id: str | None = None) -> None:
        self.run_id = run_id
        self._skips: dict[tuple[str, str], ConnectorSkip] = {}

    def __len__(self) -> int:
        """Return how many distinct skips have been recorded."""
        return len(self._skips)

    def __iter__(self) -> Iterator[ConnectorSkip]:
        """Iterate recorded skips in first-seen order."""
        return iter(self._skips.values())

    @property
    def entries(self) -> tuple[ConnectorSkip, ...]:
        """Return the recorded skips in first-seen order."""
        return tuple(self._skips.values())

    def clear(self) -> None:
        """Discard every recorded skip, e.g. between independent sync runs."""
        self._skips.clear()

    def record(self, descriptor: AttachmentSourceDescriptor) -> None:
        """Add one deliberately unadmitted attachment to the report.

        An admitted descriptor is not a skip. A ``failed`` descriptor is an
        unexpected description error, not a deliberate admission-policy skip, and
        is reported elsewhere; neither is recorded here.
        """
        if descriptor.status not in ("skipped", "unsupported"):
            return
        reason = descriptor.skip_reason or _UNADMITTED
        key = (descriptor.attachment_id, reason)
        if key in self._skips:
            return
        self._skips[key] = ConnectorSkip(
            path=descriptor.title or descriptor.attachment_id,
            reason=reason,
            detail=descriptor.reason or descriptor.status,
            item_id=descriptor.attachment_id,
        )
        logger.warning(
            "attachment_skipped reason=%s attachment_id=%s run_id=%s",
            reason,
            descriptor.attachment_id,
            self.run_id,
        )
