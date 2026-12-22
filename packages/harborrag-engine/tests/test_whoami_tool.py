"""The ``whoami`` tool returns the caller's summary, as ``GET /v1/me`` does."""

from __future__ import annotations

import jsonschema
import pytest

from harborrag_core.contracts.access import CallerSummary
from harborrag_core.contracts.errors import HarborAuthError
from harborrag_core.contracts.tools import ToolBehavior, ToolInvocationContext
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security import AccessContext
from harborrag_core.security.canary_corpus import CANARY_CORPUS
from harborrag_core.security.grants import CallerAccess
from harborrag_core.testing.access_fakes import InMemoryAccessStore
from harborrag_engine.security import AccessService, AccessServiceOptions
from harborrag_engine.tools.catalog import build_reader_tool_catalog
from harborrag_engine.tools.references import KnowledgeReferenceStore
from harborrag_engine.tools.whoami import WHOAMI_OUTPUT_SCHEMA, WHOAMI_TOOL, WhoAmITool

pytestmark = [pytest.mark.unit, pytest.mark.acl]

KEY_NAMES = tuple(key.name for key in CANARY_CORPUS.keys)
TENANT_A = TenantId("CANARY-TENANT-A")
STRANGER = "user:usr_x"


@pytest.fixture
def world() -> tuple[InMemoryAccessStore, dict[str, str]]:
    """The canary corpus in an in-memory store, with each key's raw value."""
    store, raw_keys = InMemoryAccessStore.from_corpus(CANARY_CORPUS)
    return store, dict(raw_keys)


async def _caller(world: tuple[InMemoryAccessStore, dict[str, str]], name: str) -> CallerAccess:
    """Resolve the canary key ``name`` the way a transport does."""
    store, raw_keys = world
    service = AccessService(store, AccessServiceOptions(environment="dev"))
    return await service.context_for_key(raw_keys[name])


@pytest.mark.asyncio
async def test_whoami_returns_the_caller_summary(
    world: tuple[InMemoryAccessStore, dict[str, str]],
) -> None:
    """Kills: a summary built from ``AccessContext`` alone, without groups or grants."""
    hr = await _caller(world, "hr.user")
    context = ToolInvocationContext(
        access=AccessContext(principal_id=hr.caller.principal_id, tenant_id=TENANT_A), caller=hr
    )

    result = await WhoAmITool().call({}, principal_id=hr.caller.principal_id, context=context)

    assert result == CallerSummary.from_access(hr).model_dump(mode="json")
    grants = result["grants"]
    assert isinstance(grants, list)
    assert len(grants) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context",
    [None, ToolInvocationContext(access=AccessContext(principal_id=STRANGER, tenant_id=TENANT_A))],
    ids=["no_context", "no_caller"],
)
async def test_whoami_without_a_caller_is_unauthenticated(
    context: ToolInvocationContext | None,
) -> None:
    """Kills: an empty summary or a forbidden refusal instead of unauthenticated."""
    with pytest.raises(HarborAuthError) as refused:
        await WhoAmITool().call({}, principal_id=STRANGER, context=context)

    assert refused.value.forbidden is False
    assert str(refused.value) == "invalid API key"


@pytest.mark.asyncio
@pytest.mark.parametrize("key_name", KEY_NAMES)
async def test_whoami_output_schema_accepts_every_canary_summary(
    world: tuple[InMemoryAccessStore, dict[str, str]], key_name: str
) -> None:
    """Kills: a schema that refuses a service key's null user or a caller's null role."""
    summary = CallerSummary.from_access(await _caller(world, key_name)).model_dump(mode="json")

    jsonschema.validate(summary, WHOAMI_OUTPUT_SCHEMA)


@pytest.mark.asyncio
async def test_whoami_output_schema_accepts_legacy_owner_present_and_absent(
    world: tuple[InMemoryAccessStore, dict[str, str]],
) -> None:
    """Kills: ``legacy_owner`` required by the schema, or typed as null only."""
    store, _ = world
    store.set_legacy_owner("hr.user", "user-alex")
    summary = CallerSummary.from_access(await _caller(world, "hr.user")).model_dump(mode="json")

    assert summary["legacy_owner"] == "user-alex"
    jsonschema.validate(summary, WHOAMI_OUTPUT_SCHEMA)
    del summary["legacy_owner"]
    jsonschema.validate(summary, WHOAMI_OUTPUT_SCHEMA)


def test_whoami_takes_no_arguments_and_changes_nothing() -> None:
    """Kills: an input schema open to identity arguments, or no read-only hint."""
    spec = WhoAmITool.spec

    assert spec.input_schema == {"type": "object", "properties": {}, "additionalProperties": False}
    assert spec.behavior == ToolBehavior(read_only=True, idempotent=True)
    assert spec.output_schema is WHOAMI_OUTPUT_SCHEMA


def test_catalog_lists_whoami_last() -> None:
    """Kills: ``whoami`` missing, or placed before the tools clients already know."""
    tools = build_reader_tool_catalog(None, KnowledgeReferenceStore())

    assert isinstance(tools[-1], WhoAmITool)
    assert [tool.spec.name for tool in tools].count(WHOAMI_TOOL) == 1
    assert WHOAMI_TOOL == "whoami"
