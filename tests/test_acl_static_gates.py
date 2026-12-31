"""Static gates over shipped source.

No testing imports, pytest in ``testing`` modules, read-path system contexts, presigns,
permission-snapshot reads, keys built outside the admin service, admin keys issued without
an actor by an unlisted caller, caller-less tenant-wide reads or names of the removed
shared-tenant settings.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.acl]

ROOT = Path(__file__).resolve().parents[1]
TESTING_COMPONENT = "testing"
PACKAGE_PREFIX = "harborrag_"


MIN_SCANNED_SOURCE_FILES = 100
"""Fewer shipped source files than this means the scan lost its glob."""
CHECKED_PACKAGE = "harborrag_core.security"

READ_PATHS = (
    "packages/harborrag-engine/src/harborrag_engine/retrieval",
    "packages/harborrag-engine/src/harborrag_engine/tools",
    "packages/harborrag-engine/src/harborrag_engine/chat",
    "packages/harborrag-runtime/src/harborrag_runtime/retrieval",
    "packages/harborrag-runtime/src/harborrag_runtime/application/chat",
    "packages/harborrag-runtime/src/harborrag_runtime/application/search.py",
    "packages/harborrag-runtime/src/harborrag_runtime/sdk",
    "packages/harborrag-runtime/src/harborrag_runtime/composition/readers.py",
    "packages/harborrag-runtime/src/harborrag_runtime/chat",
    "packages/harborrag-app/src/harborrag_app",
    "packages/harborrag-mcp-server/src/harborrag_mcp_server",
)
"""Source that serves a caller's reads. Every path must exist."""
SYSTEM_CONTEXT_CLASSES = frozenset({"AccessContext", "StorageOperationContext"})
MIN_SCANNED_READ_FILES = 210
"""Fewer read-path files than this means files moved out from under a listed directory."""
RETRIEVAL_SERVICE = "packages/harborrag-engine/src/harborrag_engine/retrieval/service/service.py"
PRESIGN = "presign_download"
OBJECT_STORE_ADAPTER = (
    "packages/harborrag-adapters/src/harborrag_adapters/repositories/object_store"
)
"""The only source that may reach ``presign_download``."""
OBJECT_STORE_PORT = "packages/harborrag-core/src/harborrag_core/ports/storage.py"
ADAPTERS_SOURCE = "packages/harborrag-adapters/src"
"""Adapters implement the snapshot reads, so the snapshot gate leaves them out."""
DOCUMENT_SNAPSHOT_READS = frozenset(
    {
        "allowed_document_ids",
        "authorized_document_ids",
        "allowed_source_scope_ids",
        "authorized_source_scope_ids",
    }
)
"""Topology store methods that list the documents or source scopes a caller may read."""
SERVING_BUILD_READS = frozenset(
    {"active_mentions", "active_assertions", "eligible_build_ids", "eligible_artifact_ids"}
)
"""Topology store methods that keep only builds whose permission snapshot the caller may read."""
SNAPSHOT_READS = DOCUMENT_SNAPSHOT_READS | SERVING_BUILD_READS
"""Topology store methods that read the permission snapshots.

``list_readable_sources`` is left out, because the retrieval service and the knowledge
facade have a method of that name too.
"""
TOPOLOGY_SEARCH_PORT = "packages/harborrag-core/src/harborrag_core/topology/search.py"
"""The port that declares every snapshot read."""
TOPOLOGY_LANE_REASON = "the topology lane, closed under ACL; the graph-filter epic replaces it"
KEY_ISSUE = "KeyIssue"
KEY_ISSUER = "packages/harborrag-engine/src/harborrag_engine/security/access_admin_service.py"
"""The only shipped source outside ``testing`` that may build a ``KeyIssue``."""
ADMIN_KEY_ISSUES = frozenset({"bootstrap_admin", "reissue_admin_key"})
"""The admin service's methods that issue a tenant admin's key and check no caller."""
ADMIN_KEY_ISSUERS = (
    "packages/harborrag-app/src/harborrag_app/cli/commands/auth_bootstrap.py",
    "packages/harborrag-engine/src/harborrag_engine/security/canary_reset.py",
    "packages/harborrag-runtime/src/harborrag_runtime/security/access_operations.py",
)
"""The only shipped sources that may use them: the CLI, its runtime side and the canary reset."""
PYTEST_PACKAGE = re.compile(r"_?pytest|pytest_\w+")
"""Pytest, its internals and its plugins, matched whole."""
MIN_SCANNED_TESTING_FILES = 20
"""Fewer ``testing`` modules than this means the scan lost its glob."""
TENANT_WIDE_READS = frozenset({"published_source_scope_ids"})
"""Topology store reads that take no caller and list a whole tenant's published scopes.

They stay off the topology port on purpose, so the snapshot gate's port check cannot hold them.
"""
TENANT_WIDE_READ_ADAPTER = (
    "packages/harborrag-adapters/src/harborrag_adapters/repositories/database/"
    "ingestion_control/topology/permissions.py"
)
"""The adapter that defines every tenant-wide read."""
TENANT_WIDE_READERS = {
    "packages/harborrag-runtime/src/harborrag_runtime/topology/summary_factory.py": (
        "shared summary processing, which an operator approves for the worker's own tenant"
    ),
}
"""The only shipped source outside the adapters that may make a tenant-wide read, and why."""
REMOVED_SHARED_TENANT_NAMES = frozenset(
    {
        "corpus_mode",
        "tenant_shared",
        "ALL_TENANTS",
        "CorpusMode",
        "corpus_mode_for_tenant",
        "corpus_mode_for",
        "corpus_access_mode",
        "corpus_shared_tenant_id",
        "CORPUS_MODE_KEYS",
        "checkout_corpus_mode",
        "SHARED_TENANT_KEY",
    }
)
"""Names of the removed shared-tenant settings and of everything that read them."""
REMOVED_SETTING_VARIABLES = frozenset(
    {"HARBORRAG_CORPUS_ACCESS_MODE", "HARBORRAG_CORPUS_SHARED_TENANT_ID"}
)
"""Environment variables of the removed shared-tenant settings."""
REMOVED_SETTING_GUARD = "packages/harborrag-runtime/src/harborrag_runtime/config/settings.py"
"""The only shipped source that may name a removed setting's variable: the start-up guard."""
SHARED_TENANT_READER = (
    "packages/harborrag-adapters/src/harborrag_adapters/repositories/database/"
    "ingestion_control/summary_reads.py"
)
"""An adapter that once read the shared-tenant mode; the scan must hold it."""


@dataclass(frozen=True)
class _SnapshotReadAllowance:
    """Snapshot reads one source path may still make, and why.

    Attributes:
        names: The snapshot reads allowed there.
        reason: Why they are allowed, and what removes them.
    """

    names: frozenset[str]
    reason: str


SNAPSHOT_READ_ALLOWANCES = {
    "packages/harborrag-engine/src/harborrag_engine/retrieval/graph_visibility.py": (
        _SnapshotReadAllowance(
            DOCUMENT_SNAPSHOT_READS, "closed under ACL; the graph-filter epic replaces it"
        )
    ),
    "packages/harborrag-engine/src/harborrag_engine/topology/retrieval.py": (
        _SnapshotReadAllowance(
            frozenset({"active_mentions", "active_assertions"}), TOPOLOGY_LANE_REASON
        )
    ),
    "packages/harborrag-engine/src/harborrag_engine/retrieval/service/topology_validation.py": (
        _SnapshotReadAllowance(
            frozenset({"eligible_build_ids", "eligible_artifact_ids"}), TOPOLOGY_LANE_REASON
        )
    ),
    "packages/harborrag-runtime/src/harborrag_runtime/topology/operations.py": (
        _SnapshotReadAllowance(
            frozenset({"active_mentions", "eligible_build_ids"}),
            "no production caller; closed until the graph filter",
        )
    ),
    "packages/harborrag-engine/src/harborrag_engine/testing": _SnapshotReadAllowance(
        SNAPSHOT_READS, "fakes"
    ),
    "packages/harborrag-runtime/src/harborrag_runtime/testing": _SnapshotReadAllowance(
        SNAPSHOT_READS, "fakes"
    ),
}
"""Every source path that may still read the permission snapshots, by path."""


def _src_modules() -> Iterator[Path]:
    for path in sorted(ROOT.glob("packages/*/src/**/*.py")):
        if TESTING_COMPONENT not in path.relative_to(ROOT).parts:
            yield path


def _is_testing_module(module: str) -> bool:
    parts = module.split(".")
    return parts[0].startswith(PACKAGE_PREFIX) and TESTING_COMPONENT in parts[1:]


def _importing_package(path: Path) -> str:
    """Return the dotted package that relative imports in ``path`` resolve against."""
    parts = path.relative_to(ROOT).parts
    return ".".join(parts[3:-1])


def _absolute_module(node: ast.ImportFrom, package: str) -> str:
    """Return the dotted module a ``from`` import names, resolved against ``package``."""
    if node.level == 0:
        return node.module or ""
    base = package.split(".")
    base = base[: len(base) - (node.level - 1)]
    return ".".join([*base, *([node.module] if node.module else [])])


def _testing_imports(source: str, package: str) -> Iterator[int]:
    """Yield the line of each import in ``source`` of a HarborRAG ``testing`` module."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(_is_testing_module(alias.name) for alias in node.names):
                yield node.lineno
        elif isinstance(node, ast.ImportFrom):
            module = _absolute_module(node, package)
            names = [f"{module}.{alias.name}" for alias in node.names]
            if _is_testing_module(module) or any(map(_is_testing_module, names)):
                yield node.lineno


def test_src_modules_do_not_import_testing_modules() -> None:
    """Shipped source never imports a ``testing`` module of a HarborRAG package.

    Mutant killed: ``from harborrag_core.testing.acl_bypass import BYPASS_TESTS`` added to
    ``harborrag_core/security/canary_corpus.py``.
    """
    sources = list(_src_modules())
    offences = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in sources
        for line in _testing_imports(path.read_text(encoding="utf-8"), _importing_package(path))
    ]

    assert len(sources) > MIN_SCANNED_SOURCE_FILES
    assert offences == []


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("import harborrag_core.testing.x\n", True),
        ("from harborrag_core.testing import x\n", True),
        ("from harborrag_core import testing\n", True),
        ("from ..testing import x\n", True),
        ("from .testing.y import z\n", True),
        ("from .. import testing\n", True),
        ("from harborrag_core.security import context\n", False),
        ("from .context import AccessContext\n", False),
        ("import harborrag_core.security\n", False),
    ],
)
def test_the_checker_flags_testing_imports_and_only_those(source: str, *, flagged: bool) -> None:
    """The checker flags absolute and relative imports of a ``testing`` module.

    Mutants killed: relative imports skipped (``node.level == 0`` only), and ``from
    package import testing`` read as the package alone.
    """
    assert bool(list(_testing_imports(source, CHECKED_PACKAGE))) is flagged


def _read_path_modules() -> list[Path]:
    """Return the Python files under ``READ_PATHS``."""
    modules: list[Path] = []
    for relative in READ_PATHS:
        path = ROOT / relative
        if path.is_dir():
            modules.extend(sorted(path.rglob("*.py")))
        elif path.is_file():
            modules.append(path)
    return modules


def test_every_read_path_exists() -> None:
    """Each listed read path exists, so a renamed or moved one stays in the gate.

    Mutants killed: a listed directory renamed, such as ``harborrag_mcp_server``, which the
    scanned-file floor alone would not notice; ``application/search.py`` moved, which drops
    the search use case out of the system-context scan.
    """
    missing = [relative for relative in READ_PATHS if not (ROOT / relative).exists()]

    assert missing == []


def _system_context_calls(source: str) -> Iterator[int]:
    """Yield the line of each ``system(`` call on a ``SYSTEM_CONTEXT_CLASSES`` class."""
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = node.func.value
        name = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", None)
        if node.func.attr == "system" and name in SYSTEM_CONTEXT_CLASSES:
            yield node.lineno


def test_no_system_context_on_the_read_path() -> None:
    """No module that serves a caller's reads builds a system context.

    A system context is a whole-tenant scope, which the vector filter honours, so one on a
    read path would search the whole tenant whatever the caller may read.

    Mutant killed: a read path that passes an explicit system context, such as
    ``StorageOperationContext.system(tenant_id)`` restored in ``_retrieval_context``.
    """
    modules = _read_path_modules()
    offences = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in modules
        for line in _system_context_calls(path.read_text(encoding="utf-8"))
    ]

    assert len(modules) > MIN_SCANNED_READ_FILES
    assert ROOT / RETRIEVAL_SERVICE in modules
    assert offences == []


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("AccessContext.system(tenant)\n", True),
        ("StorageOperationContext.system(tenant, operation_kind='retrieval')\n", True),
        ("security.AccessContext.system(tenant)\n", True),
        ("AccessContext(principal_id='p', tenant_id=tenant)\n", False),
        ("StorageOperationContext.for_access(access)\n", False),
        ("platform.system()\n", False),
    ],
)
def test_the_checker_flags_system_contexts_and_only_those(source: str, *, flagged: bool) -> None:
    """The checker flags a system context built by name or through a module, only.

    Mutant killed: only bare ``AccessContext.system(`` names checked, so a context built
    through its module goes unseen.
    """
    assert bool(list(_system_context_calls(source))) is flagged


def _presign_references(source: str) -> Iterator[int]:
    """Yield the line of each ``.presign_download`` attribute or string naming it.

    The attribute is flagged whether called or only referenced. The string catches
    ``getattr`` and ``operator.methodcaller``.
    """
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Attribute) and node.attr == PRESIGN) or (
            isinstance(node, ast.Constant) and node.value == PRESIGN
        ):
            yield node.lineno


def _defines_presign(source: str) -> bool:
    """Return whether ``source`` defines a ``presign_download`` method."""
    return any(
        isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef) and node.name == PRESIGN
        for node in ast.walk(ast.parse(source))
    )


def test_presign_has_no_callers() -> None:
    """Only the object store adapter reaches ``presign_download``.

    So no caller gets a signed link. The scan covers every package's source, ``testing``
    modules included. It also checks that the port still names the method, so a rename
    cannot leave the gate scanning for nothing.

    Mutants killed: a reader that returns a presigned URL, such as
    ``await objects.presign_download(key, expires_in=60)`` added to ``immutable_evidence.py``;
    the same reader reaching it by name, ``getattr(objects, "presign_download")``.
    """
    adapter = ROOT / OBJECT_STORE_ADAPTER
    sources = sorted(ROOT.glob("packages/*/src/**/*.py"))
    offences = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in sources
        if not path.is_relative_to(adapter)
        for line in _presign_references(path.read_text(encoding="utf-8"))
    ]

    assert len(sources) > MIN_SCANNED_SOURCE_FILES
    assert adapter.is_dir()
    assert _defines_presign((ROOT / OBJECT_STORE_PORT).read_text(encoding="utf-8"))
    assert offences == []


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("await store.presign_download(key, expires_in=60)\n", True),
        ("link = self._objects.presign_download\n", True),
        ("await getattr(store, 'presign_download')(key)\n", True),
        ("sign = operator.methodcaller('presign_download', key)\n", True),
        ("async def presign_download(self, key):\n    pass\n", False),
        ('"""Never call presign_download from a reader."""\n', False),
        ("await client.generate_presigned_url('get_object')\n", False),
    ],
)
def test_the_checker_flags_presign_references_and_only_those(source: str, *, flagged: bool) -> None:
    """The checker flags a ``presign_download`` call, reference or name string only.

    Mutants killed: only calls checked, so a bound method handed to a caller goes unseen;
    only attributes checked, so ``getattr`` or ``operator.methodcaller`` on the name goes
    unseen.
    """
    assert bool(list(_presign_references(source))) is flagged


def _method_reads(source: str, names: frozenset[str]) -> Iterator[tuple[int, str]]:
    """Yield the line and name of each read in ``source`` of a method in ``names``.

    A read is the method's attribute, called or only referenced, or a string naming it, which
    catches ``getattr`` and ``operator.methodcaller``.
    """
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr in names:
            yield node.lineno, node.attr
        elif isinstance(node, ast.Constant) and node.value in names:
            yield node.lineno, str(node.value)


def _snapshot_reads(source: str) -> Iterator[tuple[int, str]]:
    """Yield the line and name of each snapshot read in ``source``."""
    return _method_reads(source, SNAPSHOT_READS)


def _allowed_snapshot_reads(path: Path) -> frozenset[str]:
    """Return the snapshot reads that the allowance holding ``path`` lets it make."""
    for allowed, allowance in SNAPSHOT_READ_ALLOWANCES.items():
        if path.is_relative_to(ROOT / allowed):
            return allowance.names
    return frozenset()


def _declares(source: str, names: frozenset[str]) -> bool:
    """Return whether ``source`` defines a method of every name in ``names``."""
    defined = {
        node.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef)
    }
    return names <= defined


def _shipped_sources_but_adapters() -> list[Path]:
    """Return every package's source file outside the adapters, ``testing`` modules included."""
    adapters = ROOT / ADAPTERS_SOURCE
    return [
        path
        for path in sorted(ROOT.glob("packages/*/src/**/*.py"))
        if not path.is_relative_to(adapters)
    ]


def test_no_reachable_code_reads_permission_snapshots() -> None:
    """Shipped source outside the adapters reads no permission snapshot but as allowed.

    Reads by ID and searches pass the access final check instead, so a later release can
    drop the snapshot tables. The scan covers every package's source but the adapters,
    ``testing`` modules included. Every allowed path must exist, and the topology port must
    still declare every read, so a move or rename cannot leave the gate scanning for nothing.

    Mutant killed: a reader that still reads snapshots, such as
    ``await self._topology.authorized_document_ids(...)`` restored in
    ``document_context.py``, which would stop the snapshot tables from being dropped.
    """
    sources = _shipped_sources_but_adapters()
    offences = [
        f"{path.relative_to(ROOT)}:{line} {name}"
        for path in sources
        for line, name in _snapshot_reads(path.read_text(encoding="utf-8"))
        if name not in _allowed_snapshot_reads(path)
    ]

    assert len(sources) > MIN_SCANNED_SOURCE_FILES
    assert [path for path in SNAPSHOT_READ_ALLOWANCES if not (ROOT / path).exists()] == []
    assert _declares((ROOT / TOPOLOGY_SEARCH_PORT).read_text(encoding="utf-8"), SNAPSHOT_READS)
    assert offences == []


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("await topology.authorized_document_ids(tenant, ids, access=access)\n", True),
        ("await self._repository.allowed_document_ids(tenant, access=access)\n", True),
        ("read = repository.allowed_source_scope_ids\n", True),
        ("await getattr(store, 'allowed_document_ids')(tenant)\n", True),
        ("read = operator.methodcaller('authorized_source_scope_ids', tenant)\n", True),
        ("await self._repository.active_mentions(tenant, terms, access=access)\n", True),
        ("await repository.eligible_build_ids(tenant, builds, access=access)\n", True),
        ("async def authorized_document_ids(self, tenant_id):\n    pass\n", False),
        ("await service.list_readable_sources(request)\n", False),
        ('"""Never call authorized_document_ids from a reader."""\n', False),
    ],
)
def test_the_checker_flags_snapshot_reads_and_only_those(source: str, *, flagged: bool) -> None:
    """The checker flags a snapshot read called, referenced or named, and nothing else.

    Mutants killed: only calls checked, so a bound method handed to a caller goes unseen;
    only attributes checked, so ``getattr`` or ``operator.methodcaller`` on the name goes
    unseen; a method definition or a docstring mistaken for a read; the serving-build
    reads left out of ``SNAPSHOT_READS``, so the topology lane's reads go unseen.
    """
    assert bool(list(_snapshot_reads(source))) is flagged


@pytest.mark.parametrize(
    ("relative", "name", "allowed"),
    [
        (
            "packages/harborrag-runtime/src/harborrag_runtime/topology/operations.py",
            "active_mentions",
            True,
        ),
        (
            "packages/harborrag-runtime/src/harborrag_runtime/topology/operations.py",
            "authorized_document_ids",
            False,
        ),
        (
            "packages/harborrag-engine/src/harborrag_engine/retrieval/graph_visibility.py",
            "eligible_artifact_ids",
            False,
        ),
        (
            "packages/harborrag-engine/src/harborrag_engine/testing/retrieval_fakes.py",
            "eligible_artifact_ids",
            True,
        ),
        (
            "packages/harborrag-engine/src/harborrag_engine/retrieval/service/document_context.py",
            "authorized_document_ids",
            False,
        ),
        (
            "packages/harborrag-engine/src/harborrag_engine/retrieval/graph_visibility.py",
            "active_mentions",
            False,
        ),
        (
            "packages/harborrag-engine/src/harborrag_engine/retrieval/service/topology_validation.py",
            "eligible_build_ids",
            True,
        ),
        (
            "packages/harborrag-engine/src/harborrag_engine/retrieval/service/topology_validation.py",
            "authorized_document_ids",
            False,
        ),
    ],
)
def test_each_allowance_covers_only_its_own_reads(
    relative: str, name: str, *, allowed: bool
) -> None:
    """An allowed path may make only the snapshot reads its allowance names.

    Mutants killed: allowances matched by path alone, so an allowed file such as
    ``topology/operations.py`` could start any other snapshot read unseen; the graph
    visibility allowance written as every snapshot read but one, which widens it to the
    serving-build reads.
    """
    assert (name in _allowed_snapshot_reads(ROOT / relative)) is allowed


def _imported_as(tree: ast.Module, name: str) -> frozenset[str]:
    """Return every name that a ``from`` import in ``tree`` gives ``name``."""
    return frozenset(
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name == name
    )


def _key_issue_calls(source: str) -> Iterator[int]:
    """Yield the line of each ``KeyIssue(`` call, by name, by alias or through a module.

    A build through ``functools.partial`` or ``dataclasses.replace`` is not seen.
    """
    tree = ast.parse(source)
    names = {KEY_ISSUE, *_imported_as(tree, KEY_ISSUE)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in names:
            yield node.lineno
        elif isinstance(func, ast.Attribute) and func.attr == KEY_ISSUE:
            yield node.lineno


def test_only_the_admin_service_builds_key_issues() -> None:
    """Shipped source builds a ``KeyIssue`` only in the admin service.

    Fakes under ``testing`` may build one too. Every key, the canary reset's included, is
    then issued and audited through ``AccessAdminService``. The admin service must still
    build one, so a rename cannot leave the gate scanning for nothing.

    Mutant killed: another module issuing system keys, such as a ``KeyIssue(...)`` built in
    ``harborrag_engine/security/canary_reset.py`` and applied to the store directly.
    """
    sources = list(_src_modules())
    issuer = ROOT / KEY_ISSUER
    offences = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in sources
        if path != issuer
        for line in _key_issue_calls(path.read_text(encoding="utf-8"))
    ]

    assert len(sources) > MIN_SCANNED_SOURCE_FILES
    assert list(_key_issue_calls(issuer.read_text(encoding="utf-8")))
    assert offences == []


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("issue = KeyIssue(key_id=key_id, owner=owner, name=name)\n", True),
        ("issue = access_admin.KeyIssue(key_id, owner, name)\n", True),
        ("from ports.access import KeyIssue as Issue\nissue = Issue(key_id, owner)\n", True),
        ("def build():\n    from ports import KeyIssue as K\n    return K(key_id)\n", True),
        ("from ports.access import KeyIssue as Issue\nassert isinstance(c, Issue)\n", False),
        ("from ports.access import IssuedKey as Issue\nissued = Issue(key_id)\n", False),
        ("match change:\n    case KeyIssue():\n        pass\n", False),
        ("if isinstance(change, KeyIssue):\n    pass\n", False),
        ("issued = IssuedKey(key_id, owner, name, expires_at, raw_key)\n", False),
    ],
)
def test_the_checker_flags_key_issue_calls_and_only_those(source: str, *, flagged: bool) -> None:
    """The checker flags a ``KeyIssue`` built by name, by alias or through its module, only.

    Mutants killed: only bare ``KeyIssue(`` names checked, so one built through its module
    or under an import alias goes unseen; a ``case KeyIssue():`` pattern or an
    ``isinstance`` check taken for a build.
    """
    assert bool(list(_key_issue_calls(source))) is flagged


def _admin_key_uses(source: str) -> Iterator[tuple[int, str]]:
    """Yield the line and name of each use in ``source`` of a name in ``ADMIN_KEY_ISSUES``.

    A use is an attribute, a string equal to the name, or a ``from`` import of it, which any
    call by the bare name needs.
    """
    yield from _method_reads(source, ADMIN_KEY_ISSUES)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in ADMIN_KEY_ISSUES:
                    yield node.lineno, alias.name


def test_only_listed_callers_issue_admin_keys_without_an_actor() -> None:
    """Shipped source issues an admin's key without a caller to check only where listed.

    ``bootstrap_admin`` and ``reissue_admin_key`` check no caller, because the first admin of
    a tenant has nobody to authorize it. The CLI's operator holds the management DSN, and the
    canary reset runs on test tenants. The admin service must still define both methods and
    every listed caller must still use one, so a rename or a move cannot leave the gate
    scanning for nothing.

    Mutant killed: a request path that issues an admin key, such as a
    ``service.bootstrap_admin(...)`` call added to the ``/v1/admin/keys`` route.
    """
    sources = list(_src_modules())
    uses = {
        path.relative_to(ROOT).as_posix(): list(_admin_key_uses(path.read_text(encoding="utf-8")))
        for path in sources
    }
    offences = [
        f"{relative}:{line} {name}"
        for relative, found in uses.items()
        if relative not in ADMIN_KEY_ISSUERS
        for line, name in found
    ]

    assert len(sources) > MIN_SCANNED_SOURCE_FILES
    assert _declares((ROOT / KEY_ISSUER).read_text(encoding="utf-8"), ADMIN_KEY_ISSUES)
    assert [relative for relative in ADMIN_KEY_ISSUERS if not uses.get(relative)] == []
    assert offences == []


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("await admin.bootstrap_admin(request, deliver=deliver)\n", True),
        ("issue = resources.service.reissue_admin_key\n", True),
        ("await getattr(admin, 'bootstrap_admin')(request)\n", True),
        ("from security.access_operations import bootstrap_admin\n", True),
        ("from security.access_operations import reissue_admin_key as again\n", True),
        ("async def bootstrap_admin(self, request):\n    pass\n", False),
        ("await admin.issue_key(actor, request)\n", False),
        ("hint = 'run harborrag auth bootstrap-admin'\n", False),
        ('"""``bootstrap_admin`` hands the key over once."""\n', False),
    ],
)
def test_the_checker_flags_admin_key_issues_and_only_those(source: str, *, flagged: bool) -> None:
    """The checker flags either method called, referenced, named or imported, and no prose.

    Mutants killed: only calls checked, so a bound method handed to a caller goes unseen;
    imports left out, so the runtime's functions of the same names, called bare, go unseen;
    a definition or a docstring mistaken for a use.
    """
    assert bool(list(_admin_key_uses(source))) is flagged


def _pytest_imports(source: str) -> Iterator[int]:
    """Yield the line of each import in ``source`` of pytest, its internals or a plugin."""
    for node in ast.walk(ast.parse(source)):
        match node:
            case ast.Import(names=aliases):
                modules = [alias.name for alias in aliases]
            case ast.ImportFrom(module=str() as module, level=0):
                modules = [module]
            case _:
                continue
        if any(PYTEST_PACKAGE.fullmatch(module.split(".")[0]) for module in modules):
            yield node.lineno


def test_no_testing_module_imports_pytest() -> None:
    """The fakes and corpora that wheels ship import without pytest installed.

    A wheel installs no test extra, so a ``testing`` module that imports pytest breaks for
    everyone who uses it outside this repository.

    Mutant killed: ``import pytest`` in a ``testing`` module, such as for a fixture kept
    beside the fake it returns.
    """
    modules = [
        path
        for path in sorted(ROOT.glob("packages/*/src/**/*.py"))
        if TESTING_COMPONENT in path.relative_to(ROOT).with_suffix("").parts
    ]
    offences = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in modules
        for line in _pytest_imports(path.read_text(encoding="utf-8"))
    ]

    assert len(modules) > MIN_SCANNED_TESTING_FILES
    assert offences == []


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ("import pytest\n", True),
        ("import json, pytest as pt\n", True),
        ("from pytest import MonkeyPatch\n", True),
        ("from _pytest.fixtures import SubRequest\n", True),
        ("import pytest_asyncio\n", True),
        ("def fake():\n    import pytest\n", True),
        ("if TYPE_CHECKING:\n    from pytest import FixtureRequest\n", True),
        ("from .pytest import helper\n", False),
        ("import pytesting\n", False),
        ("note = 'import pytest'\n", False),
    ],
)
def test_the_checker_flags_pytest_imports_and_only_those(source: str, *, flagged: bool) -> None:
    """The checker flags every form of a pytest import, wherever the statement stands.

    Mutants killed: only top-level statements checked, so an import inside a function goes
    unseen; ``from`` imports or plugins left out; a prefix match that flags ``pytesting``.
    """
    assert bool(list(_pytest_imports(source))) is flagged


def test_only_summary_processing_makes_a_tenant_wide_read() -> None:
    """No shipped source outside the adapters makes a caller-less tenant-wide read, bar one.

    Shared summary processing may list every published scope of the worker's own tenant.
    Any other caller would hand every one of its callers that whole list, whatever their
    grants. The adapter must still define every read and the one reader must still make it,
    so a rename or a move cannot leave the gate scanning for nothing.

    Mutant killed: a read path that calls ``published_source_scope_ids`` as a scope
    allowlist, such as a call added to ``harborrag_runtime/retrieval/composition.py``.
    """
    sources = _shipped_sources_but_adapters()
    offences = [
        f"{path.relative_to(ROOT)}:{line} {name}"
        for path in sources
        for line, name in _method_reads(path.read_text(encoding="utf-8"), TENANT_WIDE_READS)
        if path.relative_to(ROOT).as_posix() not in TENANT_WIDE_READERS
    ]
    readers_still_reading = [
        relative
        for relative in TENANT_WIDE_READERS
        if list(_method_reads((ROOT / relative).read_text(encoding="utf-8"), TENANT_WIDE_READS))
    ]

    assert len(sources) > MIN_SCANNED_SOURCE_FILES
    assert _declares(
        (ROOT / TENANT_WIDE_READ_ADAPTER).read_text(encoding="utf-8"), TENANT_WIDE_READS
    )
    assert readers_still_reading == list(TENANT_WIDE_READERS)
    assert offences == []


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        (
            "async def _all_scopes(control, settings):\n"
            "    return await control.topology.published_source_scope_ids(settings.tenant_id)\n",
            True,
        ),
        ("read = topology.published_source_scope_ids\n", True),
        ("await getattr(topology, 'published_source_scope_ids')(tenant)\n", True),
        ("async def published_source_scope_ids(self, tenant_id):\n    pass\n", False),
        ("await topology.allowed_source_scope_ids(tenant, access=access)\n", False),
    ],
)
def test_the_checker_flags_tenant_wide_reads_and_only_those(source: str, *, flagged: bool) -> None:
    """The checker flags a tenant-wide read called, referenced or named, and nothing else.

    Mutants killed: only calls checked, so a bound method handed to a caller goes unseen;
    ``getattr`` on the name unseen; a method definition mistaken for a read.
    """
    assert bool(list(_method_reads(source, TENANT_WIDE_READS))) is flagged


def _identifiers(node: ast.AST) -> Iterator[str]:
    """Yield every name and string value that ``node`` itself carries."""
    match node:
        case ast.Name(id=name) | ast.Attribute(attr=name) | ast.arg(arg=name):
            yield name
        case ast.keyword(arg=str() as name) | ast.MatchAs(name=str() as name):
            yield name
        case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
            yield name
        case ast.alias(name=name, asname=asname):
            yield from name.split(".")
            if asname is not None:
                yield asname
        case ast.MatchClass(kwd_attrs=attributes):
            yield from attributes
        case ast.Constant(value=str() as value):
            yield value


def _removed_names(source: str, names: frozenset[str]) -> Iterator[tuple[int, str]]:
    """Yield the line and name of each use in ``source`` of a name in ``names``.

    A use is a name, attribute, keyword, parameter, definition, import, match pattern or
    string equal to one of ``names``. Prose that only mentions one in a longer string is not.
    """
    for node in ast.walk(ast.parse(source)):
        for identifier in _identifiers(node):
            if identifier in names:
                yield getattr(node, "lineno", 0), identifier


def _names_barred_in(path: Path) -> frozenset[str]:
    """Return the removed names ``path`` may not use: every one, bar the guard's variables."""
    if path == ROOT / REMOVED_SETTING_GUARD:
        return REMOVED_SHARED_TENANT_NAMES
    return REMOVED_SHARED_TENANT_NAMES | REMOVED_SETTING_VARIABLES


def test_no_code_reads_the_removed_shared_tenant_names() -> None:
    """No shipped source names a removed shared-tenant setting or anything that read one.

    The scan covers every package's source, the adapters and ``testing`` modules included.
    The settings' variables appear only in the start-up guard that refuses them, which must
    still name them, so a move cannot leave the allowance covering nothing.

    Mutants killed: a reader left behind, such as ``access.corpus_mode == "tenant_shared"``
    kept in ``summary_reads.py``; ``GraphAccessScope.tenant_shared`` kept; the CLI's
    ``ALL_TENANTS`` kept; a variable read outside the guard, such as
    ``os.environ.get("HARBORRAG_CORPUS_ACCESS_MODE")``.
    """
    sources = sorted(ROOT.glob("packages/*/src/**/*.py"))
    offences = [
        f"{path.relative_to(ROOT)}:{line} {name}"
        for path in sources
        for line, name in _removed_names(path.read_text(encoding="utf-8"), _names_barred_in(path))
    ]
    guard = (ROOT / REMOVED_SETTING_GUARD).read_text(encoding="utf-8")

    assert len(sources) > MIN_SCANNED_SOURCE_FILES
    assert ROOT / SHARED_TENANT_READER in sources
    assert {name for _, name in _removed_names(guard, REMOVED_SETTING_VARIABLES)} == (
        REMOVED_SETTING_VARIABLES
    )
    assert offences == []


@pytest.mark.parametrize(
    ("source", "flagged"),
    [
        ('if access.corpus_mode == "tenant_shared":\n    pass\n', True),
        ("from harborrag_core.security.context import ALL_TENANTS\n", True),
        ("from harborrag_app.api import capacity_scope as SHARED_TENANT_KEY\n", True),
        ("def corpus_mode_for_tenant(mode):\n    return mode\n", True),
        ("class CorpusMode:\n    pass\n", True),
        ("def read(tenant_shared):\n    return 1\n", True),
        ("AccessContext(principal_id='p', tenant_id=t, corpus_mode='source_acl')\n", True),
        ("match scope:\n    case GraphAccessScope(tenant_shared=False):\n        pass\n", True),
        ("key = getattr(capacity_scope, 'SHARED_TENANT_KEY')\n", True),
        ("mode = os.environ.get('HARBORRAG_CORPUS_ACCESS_MODE')\n", True),
        ('"""The tenant-shared corpus mode and ALL_TENANTS are gone."""\n', False),
        ("scope = AccessScope.whole_tenant(tenant)\n", False),
        ("MULTI_TENANT_CAPACITY_KEY = '@multi-tenant'\n", False),
        ("summary_shared = tenant_shared_processing\n", False),
    ],
)
def test_the_checker_flags_removed_shared_tenant_names_and_only_those(
    source: str, *, flagged: bool
) -> None:
    """The checker flags each form a removed name can take in code, and no prose.

    Mutants killed: imports, definitions, parameters, keywords or match patterns left out
    of the walk, so ``from … import ALL_TENANTS``, ``def corpus_mode_for_tenant`` or
    ``case GraphAccessScope(tenant_shared=False)`` goes unseen; strings left out, so
    ``getattr`` or an environment read goes unseen; a substring match, which flags a
    docstring or a longer name.
    """
    names = REMOVED_SHARED_TENANT_NAMES | REMOVED_SETTING_VARIABLES

    assert bool(list(_removed_names(source, names))) is flagged


@pytest.mark.parametrize(
    ("relative", "variables_barred"),
    [
        (REMOVED_SETTING_GUARD, False),
        ("packages/harborrag-runtime/src/harborrag_runtime/config/checkout.py", True),
        ("packages/harborrag-mcp-server/src/harborrag_mcp_server/__main__.py", True),
    ],
)
def test_only_the_start_up_guard_may_name_the_removed_variables(
    relative: str, *, variables_barred: bool
) -> None:
    """The settings' variables are allowed in the guard alone, and the code names nowhere.

    Mutants killed: the allowance matched by folder, so the checkout or the MCP entry
    module could read a removed variable unseen; the code names allowed in the guard too.
    """
    barred = _names_barred_in(ROOT / relative)

    assert REMOVED_SHARED_TENANT_NAMES <= barred
    assert REMOVED_SETTING_VARIABLES.isdisjoint(barred) is not variables_barred
