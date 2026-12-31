"""Every vector and graph read implementation runs in its port's access contract.

A scan of shipped source and of the shared test fixtures finds each class that reads
through the vector or the graph port, by its module-qualified name, ``module:Qualname``.
Each must be listed by its contract suite or named here as a delegate, with the reason it
needs no contract run.

A class reads when its own body defines a vector read that takes a scope, through a
parameter whose name holds ``access``, ``*args`` or ``**kwargs``, or defines a graph read
by name; when it assigns a read name in its body, or a module assigns one onto it; or when
it subclasses a reading class and defines anything of its own, such as an override of the
parent's refusal helper. Empty subclasses pass reads on to their descendants without
requiring a separate contract. Protocols are skipped. Doubles local to one test module are out
of scope.
"""

from __future__ import annotations

import ast
import functools
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.acl]

ROOT = Path(__file__).resolve().parents[1]
SCANNED_TREES = (("packages/*/src", "**/*.py"), ("packages/*/tests", "**/fixtures/*.py"))
"""Each tree whose files the gate scans, as a root glob and a file glob under it.

A module's dotted name is its path under the root, as Python imports it.
"""
MIN_SCANNED_FILES = 1000
"""Fewer scanned files than this means a glob stopped matching."""
VECTOR_CONTRACT = "packages/harborrag-runtime/tests/acl/test_vector_port_access_contract.py"
GRAPH_CONTRACT = "packages/harborrag-runtime/tests/acl/test_graph_port_access_contract.py"
VECTOR_LIST = "VECTOR_CONTRACT_IMPLEMENTATIONS"
GRAPH_LIST = "GRAPH_CONTRACT_IMPLEMENTATIONS"
VECTOR_READS = frozenset({"search", "sparse_search", "hybrid_search", "distinct_values"})
SCOPE_PARAMETER_PART = "access"
"""A vector read counts when one of its parameter names holds this, or it takes ``*args``
or ``**kwargs``; other methods named ``search`` take no scope and are not vector reads."""
GRAPH_READS = frozenset(
    {"traverse", "resolve_nodes", "search_triplets", "find_paths", "expand_subgraph"}
)
"""Graph reads count by name, since their scope travels in the query or ``access_scope``."""
PROTOCOL = "Protocol"
INIT_MODULE = "__init__"
MAX_RESOLUTION_DEPTH = 10
"""How many re-exports the base resolution follows before it gives up on a name."""

CONTRACT_DELEGATES: Mapping[str, str] = {
    "harborrag_adapters.repositories.vector.base:HarborVectorRepository": (
        "the abstract base of the vector adapters, whose reads are all abstract"
    ),
    "harborrag_adapters.repositories.vector.qdrant.query:QdrantQueryExecutor": (
        "runs the Qdrant repository's queries; only the repository calls it"
    ),
    "harborrag_engine.retrieval.authoritative:AuthoritativeProjectionSearch": (
        "a use case over the vector port, not an implementation"
    ),
    "harborrag_runtime.retrieval.facades:GraphFacade": (
        "refuses every graph search with GraphSearchClosedError before any store"
    ),
}
"""Read classes that need no contract run, by module-qualified name, with the reason."""


class Port(StrEnum):
    """The port whose access contract a read class must run in."""

    VECTOR = "vector"
    GRAPH = "graph"


@dataclass
class _ClassFacts:
    """What the scan learns about one class from its own module.

    Attributes:
        module: Dotted name of the defining module.
        bases: The base expressions, as written.
        ports: Ports of the reads the class defines itself.
        defines_anything: Whether its body holds any statement but a docstring, ``pass`` or
            a bare annotation.
        protocol: Whether ``Protocol`` is among its bases.
    """

    module: str
    bases: list[ast.expr]
    ports: set[Port] = field(default_factory=set)
    defines_anything: bool = False
    protocol: bool = False


def _base_name(base: ast.expr) -> str | None:
    """Return the class name a base expression ends in, without module or type arguments."""
    target = base.value if isinstance(base, ast.Subscript) else base
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


def _takes_scope(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Tell whether ``function`` can receive a scope: an access-named or catch-all parameter."""
    arguments = function.args
    names = (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)
    named = any(SCOPE_PARAMETER_PART in argument.arg for argument in names)
    return named or arguments.vararg is not None or arguments.kwarg is not None


def _read_ports(name: str, function: ast.FunctionDef | ast.AsyncFunctionDef | None) -> set[Port]:
    """Return the ports a member named ``name`` reads through; ``function`` is its definition."""
    ports: set[Port] = set()
    if name in VECTOR_READS and (function is None or _takes_scope(function)):
        ports.add(Port.VECTOR)
    if name in GRAPH_READS:
        ports.add(Port.GRAPH)
    return ports


def _body_statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield the statements of a class body, inside ``if``, ``try``, ``with`` and loops too."""
    for statement in body:
        yield statement
        if isinstance(statement, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for block in ("body", "orelse", "finalbody"):
            yield from _body_statements(getattr(statement, block, []))
        for handler in getattr(statement, "handlers", []):
            yield from _body_statements(handler.body)


def _assigned_names(statement: ast.stmt) -> list[str]:
    """Return the plain names an assignment statement binds."""
    if isinstance(statement, ast.Assign):
        return [target.id for target in statement.targets if isinstance(target, ast.Name)]
    if isinstance(statement, ast.AnnAssign) and statement.value is not None:
        return [statement.target.id] if isinstance(statement.target, ast.Name) else []
    return []


def _is_filler(statement: ast.stmt) -> bool:
    """Tell whether a class-body statement defines nothing: a docstring, ``pass`` or annotation."""
    docstring = isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
    bare_annotation = isinstance(statement, ast.AnnAssign) and statement.value is None
    return docstring or bare_annotation or isinstance(statement, ast.Pass)


def _class_facts(node: ast.ClassDef, module: str) -> _ClassFacts:
    """Return what ``node``'s own body says about its reads."""
    facts = _ClassFacts(
        module=module,
        bases=list(node.bases),
        protocol=any(_base_name(base) == PROTOCOL for base in node.bases),
        defines_anything=any(not _is_filler(statement) for statement in node.body),
    )
    for statement in _body_statements(node.body):
        if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef):
            facts.ports |= _read_ports(statement.name, statement)
        for name in _assigned_names(statement):
            facts.ports |= _read_ports(name, None)
    return facts


@dataclass
class _ModuleFacts:
    """The classes and imported names of one scanned module.

    Attributes:
        classes: Each class by its qualified name inside the module.
        imports: Each imported name, as a module name or a ``(module, name)`` pair.
        package: Dotted package that relative imports resolve against.
        tree: The parsed module.
    """

    classes: dict[str, _ClassFacts]
    imports: dict[str, str | tuple[str, str]]
    package: str
    tree: ast.Module


def _classes(tree: ast.Module, module: str) -> dict[str, _ClassFacts]:
    """Return every class of ``tree``, nested ones included, by qualified name."""
    found: dict[str, _ClassFacts] = {}

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for statement in _body_statements(body):
            if isinstance(statement, ast.ClassDef):
                qualname = f"{prefix}{statement.name}"
                found[qualname] = _class_facts(statement, module)
                visit(statement.body, f"{qualname}.")
            elif isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef):
                visit(statement.body, f"{prefix}{statement.name}.<locals>.")

    visit(tree.body, "")
    return found


def _absolute(node: ast.ImportFrom, package: str) -> str:
    """Return the dotted module a ``from`` import names, resolved against ``package``."""
    if node.level == 0:
        return node.module or ""
    parts = package.split(".")
    parts = parts[: len(parts) - (node.level - 1)]
    return ".".join([*parts, *([node.module] if node.module else [])])


def _imports(tree: ast.Module, package: str) -> dict[str, str | tuple[str, str]]:
    """Return what each module-level imported name stands for, in ``if`` and ``try`` blocks too."""
    names: dict[str, str | tuple[str, str]] = {}
    for statement in _body_statements(tree.body):
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                names[bound] = alias.name if alias.asname else bound
        elif isinstance(statement, ast.ImportFrom):
            source = _absolute(statement, package)
            for alias in statement.names:
                names[alias.asname or alias.name] = (source, alias.name)
    return names


def _module_facts(name: str, source: str) -> _ModuleFacts:
    """Parse one module; a name ending in ``.__init__`` is a package."""
    tree = ast.parse(source)
    module = name.removesuffix(f".{INIT_MODULE}")
    package = module if name.endswith(f".{INIT_MODULE}") else module.rpartition(".")[0]
    return _ModuleFacts(_classes(tree, module), _imports(tree, package), package, tree)


class _Scan:
    """Resolve class names across the scanned modules and find every read class.

    Args:
        sources: Source of each module, by dotted name; a package's name ends in
            ``.__init__``.
    """

    def __init__(self, sources: Mapping[str, str]) -> None:
        facts = {name: _module_facts(name, source) for name, source in sources.items()}
        self._modules = {name.removesuffix(f".{INIT_MODULE}"): item for name, item in facts.items()}

    def _symbol(self, module: str, name: str, depth: int = 0) -> str | None:
        """Return the qualified name ``name`` in ``module`` stands for, following re-exports."""
        facts = self._modules.get(module)
        if facts is None or depth > MAX_RESOLUTION_DEPTH:
            return None
        if name in facts.classes:
            return f"{module}:{name}"
        imported = facts.imports.get(name)
        if isinstance(imported, tuple):
            source, original = imported
            nested = f"{source}.{original}"
            if nested in self._modules:
                return None
            return self._symbol(source, original, depth + 1)
        return None

    def _base(self, module: str, base: ast.expr) -> str | None:
        """Return the qualified name of a base expression, or ``None`` outside the scan."""
        target = base.value if isinstance(base, ast.Subscript) else base
        if isinstance(target, ast.Name):
            return self._symbol(module, target.id)
        if isinstance(target, ast.Attribute):
            path = ast.unparse(target.value)
            head, _, rest = path.partition(".")
            imported = self._modules[module].imports.get(head)
            if isinstance(imported, tuple):
                imported = ".".join(imported)
            if isinstance(imported, str):
                return self._symbol(".".join(filter(None, [imported, rest])), target.attr)
        return None

    def _attached(self) -> Iterator[tuple[str, set[Port]]]:
        """Yield each class a module assigns a read onto, as ``Class.read = function``."""
        for module, facts in self._modules.items():
            for statement in facts.tree.body:
                if not isinstance(statement, ast.Assign):
                    continue
                for target in statement.targets:
                    owner = target.value if isinstance(target, ast.Attribute) else None
                    if isinstance(target, ast.Attribute) and isinstance(owner, ast.Name):
                        if (qualified := self._symbol(module, owner.id)) is not None:
                            yield qualified, _read_ports(target.attr, None)

    def read_classes(self) -> set[tuple[Port, str]]:
        """Return the port and qualified name of every read class the sources define."""
        classes = {
            f"{module}:{qualname}": facts
            for module, item in self._modules.items()
            for qualname, facts in item.classes.items()
        }
        direct = {name: set(facts.ports) for name, facts in classes.items()}
        for name, attached in self._attached():
            direct[name] |= attached
        ports = {name: set(reads) for name, reads in direct.items()}
        changed = True
        while changed:
            changed = False
            for name, facts in classes.items():
                inherited = set().union(
                    *(
                        ports.get(self._base(facts.module, base) or "", set())
                        for base in facts.bases
                    )
                )
                if not inherited <= ports[name]:
                    ports[name] |= inherited
                    changed = True
        return {
            (port, name)
            for name, found in ports.items()
            if not classes[name].protocol
            for port in found
            if classes[name].defines_anything or port in direct[name]
        }


def read_classes(sources: Mapping[str, str]) -> set[tuple[Port, str]]:
    """Return the port and ``module:Qualname`` of every read class in ``sources``.

    Args:
        sources: Source of each module, by dotted name; a package's name ends in
            ``.__init__``. Bases resolve across these modules only.

    Returns:
        One ``(port, qualified name)`` pair per port each read class serves.
    """
    return _Scan(sources).read_classes()


def _scanned_files() -> dict[str, Path]:
    """Return every file the gate scans, by dotted module name."""
    files: dict[str, Path] = {}
    for root_glob, file_glob in SCANNED_TREES:
        for root in sorted(ROOT.glob(root_glob)):
            for path in sorted(root.glob(file_glob)):
                files[".".join(path.relative_to(root).with_suffix("").parts)] = path
    return files


@functools.cache
def _found_by_port() -> Mapping[Port, frozenset[str]]:
    """Return the read classes the scan finds, by port; the scan runs once per session."""
    sources = {name: path.read_text(encoding="utf-8") for name, path in _scanned_files().items()}
    found: dict[Port, set[str]] = {port: set() for port in Port}
    for port, name in read_classes(sources):
        found[port].add(name)
    return {port: frozenset(names) for port, names in found.items()}


def listed_names(source: str, name: str) -> tuple[str, ...]:
    """Return the tuple of qualified class names a module assigns to ``name`` at its top level.

    Args:
        source: Source of the contract module.
        name: The module-level variable that holds the tuple.

    Returns:
        The names, as written.
    """
    for node in ast.parse(source).body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets, value = [node.target], node.value
        elif isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        else:
            continue
        if value is not None and any(
            isinstance(target, ast.Name) and target.id == name for target in targets
        ):
            names = ast.literal_eval(value)
            assert isinstance(names, tuple)
            assert all(isinstance(item, str) for item in names)
            return names
    raise AssertionError(f"{name} is not assigned at the top level")


def _contract(port: Port) -> set[str]:
    """Return the qualified class names the port's contract suite runs."""
    path, name = (
        (VECTOR_CONTRACT, VECTOR_LIST) if port is Port.VECTOR else (GRAPH_CONTRACT, GRAPH_LIST)
    )
    return set(listed_names((ROOT / path).read_text(encoding="utf-8"), name))


def test_the_scan_reads_every_package() -> None:
    """The globs still match shipped source and the shared fixtures.

    Mutant killed: a glob that matches nothing, which passes every coverage check.
    """
    files = _scanned_files()

    assert len(files) > MIN_SCANNED_FILES
    assert any("fixtures" in path.parts for path in files.values())


def test_every_vector_read_implementation_is_in_the_contract() -> None:
    """Every vector read class is in the vector contract or is a delegate.

    Mutants killed: a vector double outside the contract that defines ``search`` with
    ``access``, ``access_scope`` or ``**kwargs``; a subclass of the engine fake that
    overrides its refusal helper; a second class that shares a contracted class's name.
    """
    missing = _found_by_port()[Port.VECTOR] - _contract(Port.VECTOR) - set(CONTRACT_DELEGATES)

    assert missing == set()


def test_every_graph_read_implementation_is_in_the_contract() -> None:
    """Every graph read class is in the graph contract or is a delegate.

    Mutants killed: a graph double outside the contract that defines ``traverse``, under an
    ``if`` or attached after the class too; a second ``FakeGraphRepository`` elsewhere that
    accepts a missing scope.
    """
    missing = _found_by_port()[Port.GRAPH] - _contract(Port.GRAPH) - set(CONTRACT_DELEGATES)

    assert missing == set()


def test_every_listed_name_is_a_class_the_scan_finds() -> None:
    """Each contract entry and delegate names a read class that exists, for the right port.

    Mutants killed: a renamed or moved class left in a list, which would keep vouching for
    nothing; a vector class listed in the graph contract.
    """
    found = _found_by_port()

    assert _contract(Port.VECTOR) - found[Port.VECTOR] == set()
    assert _contract(Port.GRAPH) - found[Port.GRAPH] == set()
    assert set(CONTRACT_DELEGATES) - found[Port.VECTOR] - found[Port.GRAPH] == set()


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param(
            "class Store:\n    async def search(self, query, *, access, context): ...\n",
            {(Port.VECTOR, "m:Store")},
            id="vector-read-with-access",
        ),
        pytest.param(
            "class Store:\n    def distinct_values(self, index, key, /, access): ...\n",
            {(Port.VECTOR, "m:Store")},
            id="sync-vector-read-with-positional-access",
        ),
        pytest.param(
            "class Store:\n    async def hybrid_search(self, query, *, access_scope): ...\n",
            {(Port.VECTOR, "m:Store")},
            id="vector-read-with-access-scope",
        ),
        pytest.param(
            "class Store:\n    async def search(self, query, **kwargs): ...\n",
            {(Port.VECTOR, "m:Store")},
            id="vector-read-with-kwargs",
        ),
        pytest.param(
            "class Service:\n    async def search(self, request, *, context): ...\n",
            set(),
            id="search-without-a-scope",
        ),
        pytest.param(
            "class Graph:\n    async def find_paths(self, query, *, context): ...\n",
            {(Port.GRAPH, "m:Graph")},
            id="graph-read-by-name",
        ),
        pytest.param(
            "class Both:\n    async def traverse(self, key): ...\n"
            "    async def hybrid_search(self, query, *, access): ...\n",
            {(Port.GRAPH, "m:Both"), (Port.VECTOR, "m:Both")},
            id="both-ports",
        ),
        pytest.param(
            "def build():\n    class Inner:\n        async def traverse(self, key): ...\n",
            {(Port.GRAPH, "m:build.<locals>.Inner")},
            id="nested-class",
        ),
        pytest.param(
            "class Alias:\n    async def _run(self, query, *, access): ...\n    search = _run\n",
            {(Port.VECTOR, "m:Alias")},
            id="read-assigned-in-the-body",
        ),
        pytest.param(
            "class Guarded:\n    if True:\n        async def traverse(self, key): ...\n",
            {(Port.GRAPH, "m:Guarded")},
            id="read-defined-under-an-if",
        ),
        pytest.param(
            "class Late:\n    pass\n\n\nasync def _walk(self, key): ...\n\n\nLate.traverse = _walk\n",
            {(Port.GRAPH, "m:Late")},
            id="read-attached-after-the-class",
        ),
        pytest.param(
            "class Port(Protocol):\n    async def search(self, query, *, access): ...\n",
            set(),
            id="protocol",
        ),
        pytest.param(
            "class Port(typing.Protocol[T]):\n    async def traverse(self, key): ...\n",
            set(),
            id="generic-protocol-through-module",
        ),
        pytest.param("async def search(query, *, access): ...\n", set(), id="module-function"),
    ],
)
def test_the_scan_finds_read_classes_and_only_those(
    source: str, expected: set[tuple[Port, str]]
) -> None:
    """The scan finds vector reads that can take a scope and graph reads by name.

    Mutants killed: protocols counted, which would demand a contract run for a port;
    graph reads required to take ``access``; an ``access_scope`` or ``**kwargs`` read
    missed; a read assigned in the body, defined under an ``if`` or attached after the
    class missed; nested classes or positional-only parameters skipped.
    """
    assert read_classes({"m": source}) == expected


PARENT = "class Fake:\n    async def search(self, query, *, access, context): ...\n"
"""A vector read class, which the inheritance cases subclass from another module."""


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        pytest.param(
            {
                "a.fakes": PARENT,
                "b.lenient": "from a.fakes import Fake\n\n\nclass Lenient(Fake):\n"
                "    def _accept(self, access): ...\n",
            },
            {(Port.VECTOR, "a.fakes:Fake"), (Port.VECTOR, "b.lenient:Lenient")},
            id="override-in-a-subclass",
        ),
        pytest.param(
            {
                "a.fakes": PARENT,
                "b.alias": "from a.fakes import Fake\n\n\nclass Same(Fake):\n"
                '    """Only a docstring."""\n',
            },
            {(Port.VECTOR, "a.fakes:Fake")},
            id="subclass-that-defines-nothing",
        ),
        pytest.param(
            {
                "a.fakes": PARENT,
                "b.alias": "from a.fakes import Fake\nclass Proxy(Fake): pass\n",
                "c.lenient": "from b.alias import Proxy\nclass Lenient(Proxy):\n"
                "    def _accept(self, *args): pass\n",
            },
            {(Port.VECTOR, "a.fakes:Fake"), (Port.VECTOR, "c.lenient:Lenient")},
            id="override-through-empty-intermediate-class",
        ),
        pytest.param(
            {
                "a.fakes": PARENT,
                "a.__init__": "from .fakes import Fake\n",
                "b.deep": "import a\n\n\nclass Deep(a.Fake):\n    flag = True\n",
            },
            {(Port.VECTOR, "a.fakes:Fake"), (Port.VECTOR, "b.deep:Deep")},
            id="subclass-through-a-package-re-export",
        ),
        pytest.param(
            {
                "a.fakes": PARENT,
                "a.__init__": "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n    from .fakes import Fake\n",
                "b.lazy": "from a import Fake\n\n\nclass Lazy(Fake):\n    flag = True\n",
            },
            {(Port.VECTOR, "a.fakes:Fake"), (Port.VECTOR, "b.lazy:Lazy")},
            id="subclass-through-a-lazy-package-export",
        ),
        pytest.param(
            {"a.fakes": PARENT, "b.same": "class Fake:\n    async def traverse(self, key): ...\n"},
            {(Port.VECTOR, "a.fakes:Fake"), (Port.GRAPH, "b.same:Fake")},
            id="same-name-in-another-module",
        ),
    ],
)
def test_the_scan_follows_subclasses_and_keeps_modules_apart(
    sources: dict[str, str], expected: set[tuple[Port, str]]
) -> None:
    """A subclass that defines anything reads as its parent does, and names keep their module.

    Mutants killed: subclasses ignored, so an override of the refusal helper goes unseen;
    re-exports not followed, or only those outside ``if TYPE_CHECKING``, which is how the
    adapter families export most names; classes keyed by bare name, so a second class of a listed
    name is vouched for by the first one's contract run.
    """
    assert read_classes(sources) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('NAMES: tuple[str, ...] = ("a:A", "b:B")\n', ("a:A", "b:B")),
        ('NAMES = ("a:A",)\n', ("a:A",)),
    ],
)
def test_the_lists_are_read_from_their_assignment(source: str, expected: tuple[str, ...]) -> None:
    """A contract's tuple is read with or without an annotation.

    Mutant killed: annotated assignments skipped, so the real tuples are never found.
    """
    assert listed_names(source, "NAMES") == expected
