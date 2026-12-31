"""How many stored rows of a control-plane table no listing shows."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class HiddenRows:
    """The rows of one table that listings skip, counted by reason.

    Attributes:
        table: Name of the table.
        wildcard: Rows stored in tenant ``*``, which no tenant record accepts.
        invalid: Rows of any other tenant that fail their record's validation.
    """

    table: str
    wildcard: int = 0
    invalid: int = 0
