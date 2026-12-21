"""Each access-control bypass attempt and the tests that prove it is refused.

Node IDs are repository-relative and carry no ``[param]`` suffix, so one ID covers every case
of a parametrized test.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BypassRow:
    """One bypass attempt, the answer it must get, and the tests that prove it.

    Attributes:
        story: The requirement the row comes from, in plain words rather than a tracker key.
        bypass: The bypass attempt, worded as the requirement words it.
        expected: The answer the attempt must get, such as "Not found".
        tests: Repository-relative pytest node IDs, with no ``[param]`` suffix.
    """

    story: str
    bypass: str
    expected: str
    tests: tuple[str, ...]


BYPASS_TESTS: tuple[BypassRow, ...] = ()
"""Every bypass row. One row may need several tests."""
