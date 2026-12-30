"""Stage service double shared by the Temporal activity tests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable


class RecordingOperations:
    """Stage service double whose every operation records its call and returns a result.

    Args:
        **results: The value each operation returns, by operation name.
    """

    def __init__(self, **results: object) -> None:
        self.results = results
        self.calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def require_expected_processing(self, processing: object, run_settings: object) -> None:
        """Accept any processing profile; the real check is synchronous."""
        del processing, run_settings

    def __getattr__(self, name: str) -> Callable[..., Awaitable[object]]:
        """Return an operation that records its call and builds the connector it is given."""

        async def operation(*args: object, **kwargs: object) -> object:
            self.calls.append((name, args, kwargs))
            connector_factory = kwargs.get("connector_factory")
            if callable(connector_factory):
                await connector_factory()
            return self.results.get(name)

        return operation
