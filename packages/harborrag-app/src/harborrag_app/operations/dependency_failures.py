"""Public names of the dependencies behind connection failures and refused logins.

``error_body`` answers ``503 dependency_unavailable`` for any exception ``failed_dependency``
names, so it must return ``None`` for a failure that is not the dependency's own.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import TracebackType

from harborrag_core.contracts.errors import HarborUnavailableError

_DEPENDENCY_BY_BACKEND = {"qdrant": "qdrant", "falkordb": "graph"}
_DEPENDENCY_BY_MODULE: tuple[tuple[str, str], ...] = (
    ("asyncpg", "postgres"),
    ("psycopg", "postgres"),
    ("sqlalchemy", "postgres"),
    ("redis", "redis"),
    ("temporalio", "temporal"),
    ("qdrant_client", "qdrant"),
    ("falkordb", "graph"),
)
_LOCAL_DATABASE_MODULES = frozenset({"aiosqlite", "sqlite3"})
_CONNECTION_FAILURE_NAMES = frozenset(
    {
        "ConnectionError",
        "TimeoutError",
        "OperationalError",
        "InterfaceError",
        "ConnectionDoesNotExistError",
        "CannotConnectNowError",
        "InvalidAuthorizationSpecificationError",
        "PostgresConnectionError",
        "ResponseHandlingException",
        "RPCError",
    }
)


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """Yield the exception and its causes, each once."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _is_connection_failure(exc: BaseException) -> bool:
    """Whether the exception reads as a lost or refused connection, a refused login included."""
    if isinstance(exc, OSError):
        return True
    return any(klass.__name__ in _CONNECTION_FAILURE_NAMES for klass in type(exc).__mro__)


def _modules(traceback: TracebackType | None) -> Iterator[str]:
    """Yield the module of each frame the traceback passed through."""
    while traceback is not None:
        yield str(traceback.tb_frame.f_globals.get("__name__", ""))
        traceback = traceback.tb_next


def _roots(exc: BaseException) -> list[str]:
    """Top-level packages of the exception class and of each frame it passed through."""
    modules = (type(exc).__module__, *_modules(exc.__traceback__))
    return [module.split(".", 1)[0] for module in modules]


def _dependency_of(exc: BaseException) -> str | None:
    """Return the dependency of the innermost frame, or of the exception class, that names one."""
    for root in reversed(_roots(exc)):
        for prefix, dependency in _DEPENDENCY_BY_MODULE:
            if root == prefix:
                return dependency
    return None


def _unavailable_store(exc: BaseException) -> str | None:
    """Name the store a translated storage error reports as unavailable.

    A storage error of another kind, such as a record of another tenant, names none.
    """
    if not isinstance(exc, HarborUnavailableError):
        return None
    backend = getattr(getattr(exc, "context", None), "backend", None)
    return _DEPENDENCY_BY_BACKEND.get(backend) if isinstance(backend, str) else None


def failed_dependency(exc: BaseException) -> str | None:
    """Name the dependency that was lost, or refused HarborRAG's login, behind ``exc``.

    A failure that passed through a SQLite driver names none: SQLite is a local file,
    not a dependency that can be down.

    Args:
        exc: An exception a use case raised; its causes are read too.

    Returns:
        ``postgres``, ``redis``, ``temporal``, ``qdrant`` or ``graph``; ``None`` when the
        exception is not such a failure of one of them.
    """
    links = list(_chain(exc))
    if any(_LOCAL_DATABASE_MODULES.intersection(_roots(link)) for link in links):
        return None
    for link in links:
        if (store := _unavailable_store(link)) is not None:
            return store
        if _is_connection_failure(link) and (dependency := _dependency_of(link)) is not None:
            return dependency
    return None
