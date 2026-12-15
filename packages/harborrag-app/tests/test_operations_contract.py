"""Every ``/v1`` route takes its access, response model and flags from ``OPERATIONS``."""

from __future__ import annotations

import builtins
import importlib
import sys

import pytest
from fastapi.routing import APIRoute

from harborrag_app.api.app import create_fastapi_app
from harborrag_app.api.auth.access import api_routes
from harborrag_app.api.settings import ApiSettings
from harborrag_app.operations.contract import OPERATIONS, dump_body, route_access, route_kwargs

pytestmark = pytest.mark.unit


def _v1_routes() -> list[APIRoute]:
    """Return the routes the app serves under ``/v1``, as their modules declare them."""
    app = create_fastapi_app(ApiSettings())
    return [
        getattr(route, "original_route", route)
        for route in api_routes(app.routes)
        if (getattr(route, "path_format", None) or route.path).startswith("/v1/")
    ]


def test_the_table_names_exactly_the_v1_routes() -> None:
    """Kills a ``/v1`` route missing from the table, or a table entry with no route."""
    names = {route.name for route in _v1_routes()}

    assert set(OPERATIONS) == names
    assert len(names) == 54


def test_every_route_matches_its_table_entry() -> None:
    """Kills a route whose decorator or key check drifts from its table entry."""
    for declared in _v1_routes():
        spec = OPERATIONS[declared.name]

        assert declared.response_model == spec.response_model, declared.name
        assert declared.status_code == spec.status_code, declared.name
        assert declared.response_model_by_alias is spec.by_alias, declared.name
        assert declared.response_model_exclude_unset is spec.exclude_unset, declared.name
        assert route_access(declared.name) == spec.access, declared.name


def test_route_kwargs_carry_the_declared_flags() -> None:
    """Kills a decorator argument left out of the entry's route arguments."""
    assert route_kwargs("list_failures") == {
        "response_model": OPERATIONS["list_failures"].response_model,
        "status_code": 200,
        "response_model_by_alias": True,
        "response_model_exclude_unset": True,
    }
    assert "operation_id" not in route_kwargs("me")


def test_schema_modules_import_without_fastapi(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kills a web framework import in the registry or its schema modules."""
    real_import = builtins.__import__

    def blocked(name: str, *args: object, **kwargs: object) -> object:
        if name.split(".")[0] in {"fastapi", "starlette"}:
            raise ModuleNotFoundError(f"No module named {name!r} (blocked by test)")
        return real_import(name, *args, **kwargs)

    for name in (
        "harborrag_app.operations.schemas.ingestions",
        "harborrag_app.operations.schemas.chat",
        "harborrag_app.operations.schemas.me",
        "harborrag_app.operations.schemas.search",
        "harborrag_app.operations.contract",
    ):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(builtins, "__import__", blocked)

    for name in (
        "harborrag_app.operations.schemas.ingestions",
        "harborrag_app.operations.schemas.chat",
        "harborrag_app.operations.schemas.me",
        "harborrag_app.operations.schemas.search",
        "harborrag_app.operations.contract",
    ):
        assert importlib.import_module(name) is not None


def test_dump_body_leaves_out_fields_the_route_leaves_out() -> None:
    """Kills ``exclude_unset`` ignored when the CLI prints a body."""
    body = dump_body("list_failures", {"items": [], "counts": {}})

    assert isinstance(body, dict)
    assert "total" not in body


def test_dump_body_serializes_with_aliases() -> None:
    """Kills field names printed where the route prints aliases."""
    body = dump_body("list_source_types", {"items": []})

    assert body == {"items": []}
