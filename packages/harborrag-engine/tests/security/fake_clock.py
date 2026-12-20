"""A controllable wall clock and monotonic counter for the access-control tests."""

from __future__ import annotations

from datetime import datetime, timedelta

from harborrag_core.security.canary_corpus import CANARY_ISSUED_AT


class FakeClock:
    """A wall clock and a monotonic counter that advance together.

    Both start at the canary corpus's issue time, so corpus keys are valid at the start.
    """

    def __init__(self) -> None:
        self.now: datetime = CANARY_ISSUED_AT
        self.ticks: float = 0.0

    def advance(self, seconds: float) -> None:
        """Move both clocks forward by ``seconds``."""
        self.now += timedelta(seconds=seconds)
        self.ticks += seconds

    def wall(self) -> datetime:
        """Return the current wall-clock time."""
        return self.now

    def monotonic(self) -> float:
        """Return the current monotonic reading in seconds."""
        return self.ticks
