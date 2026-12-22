"""In-process MCP tool registry: each call's access context, configuration, policy and audit.

Every call runs for a caller the engine resolved from a HarborRAG key, or under a trusted
in-process context. The registry asks ``AccessService.check_request`` for the tool's action
and the named tenant, and sets the resolved tenant as the tool's ``tenant_id``. Only read
tools are served. A tool closed under ACL is never listed, and a call to one is refused
exactly as a call to an unknown tool is. A key caller's call leaves one access decision
record, with IDs and counts only. One default policy and one audit trail are shared by
every ``McpServer`` in the process, because the module-level facade builds a new server
for each call.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from harborrag_core.config_store import SettingsLevel
from harborrag_core.contracts.access import AccessOutcome, access_outcome
from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborUnavailableError,
    HarborValidationError,
)
from harborrag_core.contracts.tools import BaseTool, ToolInvocationContext, ToolSpec
from harborrag_core.domain.validation import has_invisible_character
from harborrag_core.invariants import HarborInvariantError
from harborrag_core.security import AccessContext
from harborrag_engine.security import (
    Transport,
    access_decision,
    note_caller,
    note_invalid_request,
    note_refusal,
)
from harborrag_engine.security.access_service import INVALID_KEY_MESSAGE
from harborrag_engine.tools.access_arguments import (
    CALLER_ONLY_TOOLS,
    NARROWING_PROPERTIES,
    NARROWING_TOOLS,
    access_request,
)
from harborrag_engine.tools.budgets import ToolBudget
from harborrag_engine.tools.catalog import CLOSED_UNDER_ACL, build_reader_tool_catalog
from harborrag_engine.tools.dispatcher import ToolInvoker
from harborrag_engine.tools.failures import ToolErrorCode
from harborrag_engine.tools.references import KnowledgeReferenceStore
from harborrag_mcp_server.audit import DEFAULT_AUDIT_PATH, McpAuditLog
from harborrag_mcp_server.policy import McpToolPolicy
from harborrag_mcp_server.server.base import BaseMcpServer, tool_reported_error
from harborrag_runtime.observability.access_telemetry import shared_access_telemetry
from harborrag_runtime.observability.mcp_telemetry import (
    UNKNOWN_TOOL,
    AuthFailureReason,
    McpTelemetry,
    ToolCallObservation,
    ToolCallStatus,
    shared_mcp_telemetry,
)

if TYPE_CHECKING:
    from harborrag_core.ports.config_store import ConfigProvider
    from harborrag_core.ports.reader import ReaderServices
    from harborrag_core.ports.tenant_directory import TenantDirectory
    from harborrag_core.security.grants import CallerAccess
    from harborrag_engine.security import AccessService, AccessTelemetry
    from harborrag_mcp_server.configuration import McpConfigurationStore

logger = logging.getLogger("harborrag.mcp.server")

UNAUTHENTICATED_PRINCIPAL = "unauthenticated"
"""The audit principal of a call refused before any caller was resolved."""

_TENANT_LOOKUP_TIMEOUT_SECONDS = 2.0
_default_policy = McpToolPolicy()
_CALLER_CORRECTABLE = "_harborrag_caller_correctable"
_default_audit_log: McpAuditLog | None = None
_TOP_K_KEY = "retrieval.top_k"
_VECTOR_SEARCH = "vector_search"
_CURSOR_ARGUMENT = "cursor"
_TENANT_ARGUMENT = "tenant_id"
_READ_CAPABILITY = "read"
_COUNTED_REFUSALS = {
    AccessOutcome.NOT_FOUND: AuthFailureReason.TENANT_DENIED,
    AccessOutcome.FORBIDDEN: AuthFailureReason.ROLE_DENIED,
}
_CALLER_REFUSALS: frozenset[AccessOutcome] = frozenset(
    {
        AccessOutcome.UNAUTHENTICATED,
        AccessOutcome.NOT_FOUND,
        AccessOutcome.FORBIDDEN,
        AccessOutcome.TENANT_REQUIRED,
    }
)
"""Access outcomes a call counts as refused; a permission outage counts as an error."""


def _shared_audit_log() -> McpAuditLog:
    """Create the default process audit trail on first use, not at import.

    The launched server passes its own ``McpAuditLog``; this default serves
    in-process callers that name none.
    """
    global _default_audit_log  # noqa: PLW0603 - one process-wide trail by design
    if _default_audit_log is None:
        _default_audit_log = McpAuditLog(path=DEFAULT_AUDIT_PATH)
    return _default_audit_log


@dataclass(slots=True)
class McpServer(BaseMcpServer):
    """In-process MCP transport enforcing access, policy and audit boundaries.

    Attributes:
        runtime: Reader services the default tool catalog is built from.
        tools: The tool catalog, read tools only. Left unset, it comes from the invoker or
            the runtime. The tools closed under ACL stay in it, unserved.
        policy: Limits applied when no configuration store is attached.
        audit: The trail that records every tool call.
        configuration: Tool defaults, limits and enablement, global and per tenant.
        references: Knowledge references shared with the tool catalog.
        invoker: Runs the tools. It must share the catalog in ``tools``.
        config_provider: Source of the tenant-level ``retrieval.top_k`` override.
        known_tenants: Tenants this deployment was started with.
        tenant_directory: Finds the tenants that hold content. It crosses tenants,
            so only ``tenant_choices`` reads it.
        telemetry: Traces and counts every tool call.
        access: Opens each caller's access context. Without it, a caller can run only
            the tools that read no tenant's data.
        access_telemetry: Takes the access decision record of each call a key caller
            makes.
    """

    runtime: ReaderServices | None = None
    tools: list[BaseTool] | None = None
    policy: McpToolPolicy = field(default_factory=lambda: _default_policy)
    audit: McpAuditLog = field(default_factory=_shared_audit_log)
    configuration: McpConfigurationStore | None = None
    references: KnowledgeReferenceStore = field(default_factory=KnowledgeReferenceStore)
    invoker: ToolInvoker | None = None
    config_provider: ConfigProvider | None = None
    known_tenants: tuple[str, ...] = ()
    tenant_directory: TenantDirectory | None = None
    telemetry: McpTelemetry = field(default_factory=shared_mcp_telemetry)
    access: AccessService | None = None
    access_telemetry: AccessTelemetry = field(default_factory=shared_access_telemetry)

    def __post_init__(self) -> None:
        """Build the catalog and invoker left unset and reject an inconsistent setup.

        A catalog with a tool that is not a read tool, or that declares no output schema,
        is refused, whether it came as ``tools``, through the invoker or from the runtime.
        """
        if (
            self.invoker is not None
            and self.tools is not None
            and self.tools is not self.invoker.tools
        ):
            raise HarborInvariantError("MCP discovery and invocation must share one tool catalog")
        if self.tools is None and self.invoker is not None:
            self.tools = self.invoker.tools
        if self.tools is None:
            self.tools = build_reader_tool_catalog(self.runtime, self.references)
        if self.invoker is None:
            self.invoker = ToolInvoker(self.tools)
        _require_read_tools(self.tools)
        missing_output_schema = [
            tool.spec.name for tool in self.tools if tool.spec.output_schema is None
        ]
        if missing_output_schema:
            raise HarborInvariantError(
                "Every registered MCP tool must declare an output_schema; missing for: "
                f"{', '.join(sorted(missing_output_schema))}"
            )

    async def tenant_choices(self) -> list[str]:
        """List the tenants to offer a caller who may name any tenant.

        The lookup of tenants that hold content is best effort. When it fails or
        takes too long, the configured tenants are returned alone and a warning
        is logged, so a caller can still choose one.

        Returns:
            The tenants that hold content, the tenants the deployment was started
            with and the tenants the configuration overrides, sorted.
        """
        overridden = self.configuration.snapshot().tenants if self.configuration else {}
        with_content = await self._tenants_with_content()
        return sorted({*self.known_tenants, *overridden, *with_content})

    async def _tenants_with_content(self) -> list[str]:
        """Return the directory's tenants, or none when it cannot be read in time."""
        if self.tenant_directory is None:
            return []
        try:
            async with asyncio.timeout(_TENANT_LOOKUP_TIMEOUT_SECONDS):
                return [str(tenant) for tenant in await self.tenant_directory.tenant_ids()]
        except (HarborUnavailableError, TimeoutError) as exc:
            logger.warning("tenant_directory_unavailable", extra={"error": type(exc).__name__})
            return []

    def list_tools(self, tenant_id: str | None = None) -> list[ToolSpec]:
        """List the specs of the served tools enabled for a tenant, with its configured defaults.

        A tool closed under ACL is never listed, whatever the configuration says.

        Args:
            tenant_id: The tenant whose overrides apply, or None for the global view.

        Returns:
            The enabled tools' specs.
        """
        served = self._served_tools()
        if self.configuration is None:
            return [tool.spec for tool in served]
        return [
            self.configuration.tool_spec(tool.spec, tenant_id)
            for tool in served
            if self.configuration.resolve(tool.spec.name, tenant_id).enabled
        ]

    def catalog_specs(self) -> list[ToolSpec]:
        """Return the spec of every tool in the catalog, the closed ones included.

        Configuration is validated against these specs, so a configuration file that names
        a closed tool keeps loading.

        Returns:
            The specs as the tools declare them, before any configuration.
        """
        if self.tools is None:
            raise HarborInvariantError("self.tools must not be None here")
        return [tool.spec for tool in self.tools]

    def _served_tools(self) -> list[BaseTool]:
        """Return the catalog without the tools closed under ACL."""
        if self.tools is None:
            raise HarborInvariantError("self.tools must not be None here")
        return [tool for tool in self.tools if tool.spec.name not in CLOSED_UNDER_ACL]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object] | None = None,
        *,
        caller: CallerAccess | None = None,
        context: ToolInvocationContext | None = None,
    ) -> dict[str, object]:
        """Run one tool for its caller under access, configuration, policy, audit and telemetry.

        The first failure decides. An unknown tool, or one closed under ACL, is refused
        first, before the caller's access is checked, and the two refusals are the same.
        Then the call's access context is opened: a trusted in-process ``context`` is used
        as it is, and otherwise the engine checks ``caller`` for the tool's action and named
        tenant. The resolved tenant replaces the ``tenant_id`` argument of a tool that takes
        one, so configuration, audit, schema validation and the tool all see the same
        tenant. Refusals are audited. Audit events are written off the event loop, because
        each one is flushed to disk. The call is traced, and its outcome, duration and
        result size are counted under the tool's name, or under ``unknown`` when no served
        tool has that name. An access refusal, the tool's own included, counts as refused,
        and a permission outage as an error. A served tool's call made for ``caller``
        leaves one access decision record, and the caller's key lands on the call's span.
        A call already inside a decision scope adds nothing to that scope's record, and a
        call under ``context`` leaves none.

        Args:
            name: The tool to run.
            arguments: The tool's arguments. ``tenant_id`` names a tenant the caller's
                grants reach; without it the call runs in the caller's own tenant.
            caller: The verified key holder behind the call.
            context: A trusted in-process context, used instead of ``caller``.

        Returns:
            The tool's result object.

        Raises:
            ValueError: The tool is unknown or closed under ACL, the tenant argument or a
                ``project_ids`` or ``source_ids`` list is malformed, or the arguments break
                the tool's schema or budget.
            PermissionError: The tool is disabled.
            HarborAuthError: There is neither a caller nor a context, or the caller's role
                is too low for the tool (``forbidden`` is set).
            HarborNotFoundError: The named tenant, or a named project or source, lies
                outside the caller's grants.
            TenantRequiredError: The caller reaches every tenant and names none.
            HarborAuthorizationUnavailableError: The permission store could not be read.
            GraphSearchClosedError: The tool reached the closed knowledge graph, for
                example through a ``facet.*`` filter.
            ClosedUnderAclError: The tool reached a read that cannot yet filter by the
                caller's grants.
            ExceptionGroup: The tool raised a group that holds one of these refusals. It
                is audited and counted as the most restrictive refusal in it.
        """
        payload = _stripped_tenant(arguments)
        tool = await self._served_or_refused(name, payload, caller=caller, context=context)
        with self._observed(name, _home_tenant(caller, context)) as call:
            async with self._decided(name, caller=caller, context=context):
                opened = await self._call_context(
                    tool.spec, payload, caller=caller, context=context
                )
                call.tenant_id = _call_tenant(tool.spec, opened)
                result = await self._run_tool(tool.spec, payload, opened, call.tenant_id)
            call.succeed(
                result,
                status=ToolCallStatus.TOOL_ERROR
                if tool_reported_error(result)
                else ToolCallStatus.OK,
            )
            return result

    async def refuse_unresolved_caller(
        self, name: str, arguments: Mapping[str, object], error: Exception
    ) -> None:
        """Note, count and audit a call refused while its caller was resolved.

        It is ``refuse_before_tool`` under the unauthenticated principal, because no caller
        stands behind the call.

        Args:
            name: The tool the call named.
            arguments: The call's arguments, recorded only as a hash.
            error: The access refusal.
        """
        await self.refuse_before_tool(
            name, arguments, error, principal_id=UNAUTHENTICATED_PRINCIPAL
        )

    async def refuse_before_tool(
        self, name: str, arguments: Mapping[str, object], error: Exception, *, principal_id: str
    ) -> None:
        """Note, count and audit a call that a transport refused before any tool ran.

        The call is counted under the tool's name, or ``unknown`` when no served tool has
        it, a permission outage as an error and any other refusal as refused, as
        ``call_tool`` counts its own refusals. It is counted before it is audited, so an
        audit write that fails, which propagates, never hides an outage from the error
        alert. The refusal decides the open access decision record, or one of its own where
        none is open, as on the playground route.

        Args:
            name: The tool the call named.
            arguments: The call's arguments, recorded only as a hash.
            error: The access refusal, or any other error for a request the caller has to
                correct, which is recorded as an invalid request.
            principal_id: Who called: the resolved caller's principal, or
                ``UNAUTHENTICATED_PRINCIPAL`` when nobody was resolved.
        """
        label = self.tool_label(name)
        async with access_decision(self.access_telemetry, transport=Transport.MCP, operation=label):
            if access_outcome(error) is None:
                _caller_correctable(error)
                note_invalid_request()
            else:
                note_refusal(error)
        self._count_refused_call(label, None, error)
        await asyncio.to_thread(
            self.audit_refusal, name, arguments, error, principal_id=principal_id
        )

    def audit_refusal(
        self, name: str, arguments: Mapping[str, object], error: Exception, *, principal_id: str
    ) -> None:
        """Record a call refused before its tool ran, as an attempt that ended in ``error``.

        Args:
            name: The tool the call named.
            arguments: The call's arguments, recorded only as a hash.
            error: The refusal.
            principal_id: Who called, or ``UNAUTHENTICATED_PRINCIPAL`` when nobody was
                resolved.
        """
        invocation_id = self.audit.start(name, dict(arguments), principal_id=principal_id)
        self.audit.finish(
            invocation_id,
            name,
            principal_id=principal_id,
            outcome="error",
            error_type=type(error).__name__,
        )

    def tool_label(self, name: str) -> str:
        """Return the name under which a call of ``name`` is counted and logged.

        Args:
            name: The tool a call names, which can be any text the caller typed.

        Returns:
            ``name`` when a served tool has it, else ``UNKNOWN_TOOL``.
        """
        return name if self._served_tool(name) is not None else UNKNOWN_TOOL

    def _served_tool(self, name: str) -> BaseTool | None:
        """Return the served tool called ``name``; a closed tool is not served."""
        return next((tool for tool in self._served_tools() if tool.spec.name == name), None)

    @contextmanager
    def _observed(self, label: str, tenant_id: str | None) -> Iterator[ToolCallObservation]:
        """Trace and count one call, marking how it ended when the block raises."""
        with self.telemetry.tool_call(label, tenant_id=tenant_id) as call:
            try:
                yield call
            except asyncio.CancelledError:
                call.status = ToolCallStatus.CANCELLED
                raise
            except Exception as exc:
                call.status = ToolCallStatus.REFUSED if _refused(exc) else ToolCallStatus.ERROR
                raise

    def _count_refused_call(self, label: str, tenant_id: str | None, error: Exception) -> None:
        """Trace and count a call refused before its tool ran, as ``_observed`` would."""
        with self.telemetry.tool_call(label, tenant_id=tenant_id) as call:
            call.error = error
            call.status = ToolCallStatus.REFUSED if _refused(error) else ToolCallStatus.ERROR

    async def _served_or_refused(
        self,
        name: str,
        payload: dict[str, object],
        *,
        caller: CallerAccess | None,
        context: ToolInvocationContext | None,
    ) -> BaseTool:
        """Return the served tool called ``name``, or count, audit and refuse the call.

        Args:
            name: The tool the call names.
            payload: The call's arguments.
            caller: The verified key holder behind the call.
            context: A trusted in-process context, used instead of ``caller``.

        Returns:
            The served tool.

        Raises:
            ValueError: No served tool has the name, which a tool closed under ACL is
                refused as too.
        """
        tool = self._served_tool(name)
        if tool is not None:
            return tool
        raise await self.refuse_unknown_tool(name, payload, caller=caller, context=context)

    async def refuse_unknown_tool(
        self,
        name: str,
        arguments: Mapping[str, object],
        *,
        caller: CallerAccess | None,
        context: ToolInvocationContext | None = None,
    ) -> ValueError:
        """Count a call of a tool that is not served under ``unknown``, and audit it.

        The call is counted before it is audited, so an audit write that fails, which
        propagates, never leaves it uncounted.

        Args:
            name: The tool the call names.
            arguments: The call's arguments, recorded only as a hash.
            caller: The verified key holder behind the call.
            context: A trusted in-process context, used instead of ``caller``.

        Returns:
            The refusal, for the caller of this method to raise or to answer with.
        """
        unknown = _caller_correctable(ValueError(f"Unknown MCP tool: {name}"))
        self._count_refused_call(UNKNOWN_TOOL, _home_tenant(caller, context), unknown)
        await asyncio.to_thread(
            self.audit_refusal, name, arguments, unknown, principal_id=_principal(caller, context)
        )
        return unknown

    @asynccontextmanager
    async def _decided(
        self,
        name: str,
        *,
        caller: CallerAccess | None,
        context: ToolInvocationContext | None,
    ) -> AsyncIterator[None]:
        """Record the access decision of a call made for ``caller``, noting the caller first.

        A call under a trusted ``context``, or with no caller, is not recorded here.

        Args:
            name: The served tool the call runs, which names the record's operation.
            caller: The verified key holder behind the call.
            context: A trusted in-process context, used instead of ``caller``.

        Yields:
            None: Control while the call is checked and run.
        """
        if context is not None or caller is None:
            yield
            return
        async with access_decision(self.access_telemetry, transport=Transport.MCP, operation=name):
            note_caller(caller)
            yield

    async def _call_context(
        self,
        spec: ToolSpec,
        payload: dict[str, object],
        *,
        caller: CallerAccess | None,
        context: ToolInvocationContext | None,
    ) -> ToolInvocationContext:
        """Open the call's context, and set the context's tenant as the tool's argument.

        Args:
            spec: The served tool's spec.
            payload: The call's arguments; its ``tenant_id`` is replaced in place.
            caller: The verified key holder behind the call.
            context: A trusted in-process context, used instead of ``caller``.

        Returns:
            The context the call runs under.

        Raises:
            ValueError: The call has a trusted context and names projects or sources, which
                only a caller's access check applies.
            HarborAuthError: There is neither a caller nor a context.
        """
        name = spec.name
        if context is None:
            if caller is None:
                refusal = HarborAuthError(INVALID_KEY_MESSAGE)
                await asyncio.to_thread(
                    self.audit_refusal,
                    name,
                    payload,
                    refusal,
                    principal_id=UNAUTHENTICATED_PRINCIPAL,
                )
                raise refusal
            context = await self._open_context(name, payload, caller)
        elif name in NARROWING_TOOLS and not payload.keys().isdisjoint(NARROWING_PROPERTIES):
            unapplied = _caller_correctable(
                ValueError("project_ids and source_ids need a key; narrow the context's scope")
            )
            await asyncio.to_thread(
                self.audit_refusal, name, payload, unapplied, principal_id=_principal(None, context)
            )
            raise unapplied
        if _declares_tenant(spec):
            payload[_TENANT_ARGUMENT] = str(context.access.tenant_id)
        return context

    async def _open_context(
        self, name: str, payload: dict[str, object], caller: CallerAccess
    ) -> ToolInvocationContext:
        """Open the caller's access context for one call through the engine.

        A tool that reads no tenant's data runs in the caller's own tenant with no scope.
        Every other tool runs with the context ``check_request`` returns for its action and
        named tenant. A refusal is noted on the call's decision record and counted before it
        is audited, so an audit write that fails, which propagates, never records it as
        allowed. Then it is raised.

        Args:
            name: The tool the call names.
            payload: The call's arguments, with the tenant stripped.
            caller: The verified key holder behind the call.

        Returns:
            The context, carrying the caller.

        Raises:
            HarborInvariantError: The registry has no access service.
            ValueError: The tenant argument or a ``project_ids`` or ``source_ids`` list is
                malformed, which the caller can correct.
            HarborNotFoundError: The named tenant, or a named project or source, lies
                outside the caller's grants.
            HarborAuthError: The caller's role is too low for the tool (``forbidden`` is
                set).
            TenantRequiredError: The caller reaches every tenant and names none.
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        if name in CALLER_ONLY_TOOLS:
            return ToolInvocationContext(
                access=AccessContext(
                    principal_id=caller.caller.principal_id, tenant_id=caller.caller.tenant_id
                ),
                caller=caller,
            )
        if self.access is None:
            raise HarborInvariantError("the MCP registry has no access service for tool calls")
        principal_id = caller.caller.principal_id
        try:
            request = access_request(name, payload)
        except HarborValidationError as exc:
            refusal = _caller_correctable(ValueError(str(exc)))
            note_invalid_request()
            await asyncio.to_thread(
                self.audit_refusal, name, payload, refusal, principal_id=principal_id
            )
            raise refusal from exc
        try:
            access = await self.access.check_request(caller, request)
        except Exception as exc:
            if access_outcome(exc) is None:
                raise
            note_refusal(exc)
            self.count_refusal(exc)
            await asyncio.to_thread(
                self.audit_refusal, name, payload, exc, principal_id=principal_id
            )
            raise
        return ToolInvocationContext(access=access, caller=caller)

    def count_refusal(self, error: Exception) -> None:
        """Count a not-found refusal as a refused tenant and a forbidden one as a refused role.

        Args:
            error: The access refusal. An outage and any other error are not counted.
        """
        outcome = access_outcome(error)
        reason = _COUNTED_REFUSALS.get(outcome) if outcome is not None else None
        if reason is not None:
            self.telemetry.record_auth_failure(reason)

    async def _run_tool(
        self,
        spec: ToolSpec,
        payload: dict[str, object],
        context: ToolInvocationContext,
        tenant_id: str | None,
    ) -> dict[str, object]:
        """Run one admitted tool between the two lines its audit trail holds.

        Each audit write runs to its end even when the call is cancelled during it, so every
        attempt gets exactly one completion line. A refusal the tool raises, arguments it
        refuses and a tool that is turned off are noted on the call's decision record before
        its audit line is closed, so an audit write that fails never records the call as
        allowed.
        """
        name = spec.name
        principal_id = context.access.principal_id
        invocation_id, cancelled = await _settled(
            functools.partial(
                self.audit.start, name, payload, principal_id=principal_id, tenant_id=tenant_id
            )
        )
        finish = functools.partial(
            self.audit.finish, invocation_id, name, principal_id=principal_id, tenant_id=tenant_id
        )
        try:
            if cancelled is not None:
                raise cancelled
            result = await self._invoke_admitted(
                spec, payload, dataclasses.replace(context, invocation_id=invocation_id), tenant_id
            )
        except BaseException as exc:
            note_refusal(exc)
            _finish_failed(finish, exc)
            raise
        if result.get("error_code") == ToolErrorCode.INVALID_REQUEST:
            note_invalid_request()
        reported_error = tool_reported_error(result)
        _, cancelled = await _settled(
            functools.partial(
                finish,
                outcome="error" if reported_error else "success",
                error_type="ToolReportedError" if reported_error else None,
            )
        )
        if cancelled is not None:
            raise cancelled
        return result

    async def _invoke_admitted(
        self,
        spec: ToolSpec,
        payload: dict[str, object],
        context: ToolInvocationContext,
        tenant_id: str | None,
    ) -> dict[str, object]:
        """Run one tool under its tenant's configuration and policy, as ``call_tool`` says."""
        top_k_default = await self._tenant_top_k_override(spec.name, tenant_id)
        try:
            spec, policy, defaults = self._admit(spec, payload, tenant_id, context, top_k_default)
        except (ValueError, TypeError, PermissionError) as exc:
            _caller_correctable(exc)
            note_invalid_request()
            raise
        if self.invoker is None:
            raise HarborInvariantError("MCP tool invoker is not configured")
        return await self.invoker.invoke(
            spec.name, payload, context=context, budget=policy, spec=spec, defaults=defaults
        )

    async def _tenant_top_k_override(self, name: str, tenant_id: str | None) -> int | None:
        """Return the tenant-level ``retrieval.top_k`` override for ``vector_search``.

        Args:
            name: The tool being called. Only ``vector_search`` has the override.
            tenant_id: The tenant whose settings to read.

        Returns:
            The override, or None when the tool, the tenant or the setting has none.

        Raises:
            HarborUnavailableError: The provider cannot load a never-cached tenant.
        """
        if self.config_provider is None or name != _VECTOR_SEARCH or tenant_id is None:
            return None
        effective = await self.config_provider.effective(tenant_id, SettingsLevel("tenant"))
        override = effective.override(_TOP_K_KEY)
        return override if isinstance(override, int) else None

    def _admit(
        self,
        spec: ToolSpec,
        payload: dict[str, object],
        tenant_id: str | None,
        context: ToolInvocationContext,
        top_k_default: int | None = None,
    ) -> tuple[ToolSpec, ToolBudget, dict[str, object] | None]:
        """Run every check that precedes the tool's own execution.

        These refusals -- a disabled tool, a tenant the access policy denies, oversized
        or off-schema arguments -- are the caller's to correct, so ``call_tool`` marks
        them and the transport reports them in full. The invoker repeats the same checks
        on the same inputs, so they cannot disagree; anything raised after this point
        comes from the tool itself and stays masked.

        A call with a cursor gets no configured defaults. The cursor holds the values of the
        page before it, and a default would read as the caller asking for other ones.

        ``top_k_default`` replaces the configured ``top_k`` default, still clamped by the
        tool's ``top_k`` limit and the policy ceiling.
        """
        name = spec.name
        policy: ToolBudget = self.policy
        defaults: dict[str, object] | None = None
        if self.configuration is not None:
            configured = self.configuration.resolve(name, tenant_id)
            if not configured.enabled:
                raise PermissionError(f"MCP tool {name} is disabled")
            defaults = configured.defaults
            spec = self.configuration.tool_spec(spec, tenant_id)
            policy = self.configuration.policy()
            if payload.get(_CURSOR_ARGUMENT):
                defaults = {}
            if top_k_default is not None:
                defaults = {**defaults, "top_k": _clamped(top_k_default, policy, configured.limits)}
        invoker = self.invoker
        if invoker is not None:
            access_policy = invoker.access_policy
            if access_policy is not None and not access_policy.allowed(context, name):
                raise PermissionError(f"tool {name} is disabled")
            invoker.budget.narrowed(policy).check_call(spec, {**(defaults or {}), **payload})
        return spec, policy, defaults


async def _settled[T](write: Callable[[], T]) -> tuple[T, asyncio.CancelledError | None]:
    """Run one audit write in a thread to its end, even when the call is cancelled meanwhile.

    Args:
        write: The write.

    Returns:
        What the write returned, and the cancellation to raise once the trail is complete.

    Raises:
        CancelledError: The call was cancelled and the write failed; the failure is logged.
    """
    writing = asyncio.ensure_future(asyncio.to_thread(write))
    cancelled: asyncio.CancelledError | None = None
    while not writing.done():
        try:
            await asyncio.wait({writing})
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None and (failure := writing.exception()) is not None:
        _log_lost_audit_line(failure)
        raise cancelled
    return writing.result(), cancelled


def _finish_failed(finish: Callable[..., None], error: BaseException) -> None:
    """Close the audit trail of a call that ended in ``error``.

    An audit write that fails propagates in place of a failed call's error. It never takes
    the place of a cancellation, which the event loop needs to see; it is logged instead.
    """
    try:
        finish(outcome="error", error_type=type(error).__name__)
    except Exception as failure:
        if isinstance(error, Exception):
            raise
        _log_lost_audit_line(failure)


def _log_lost_audit_line(failure: BaseException) -> None:
    """Log that a cancelled call's audit line was not written, by the failure's type only."""
    logger.error("mcp_audit_write_failed", extra={"error": type(failure).__name__})


def _require_read_tools(tools: list[BaseTool]) -> None:
    """Refuse a catalog with a tool that writes, ingests or administers: MCP only reads.

    Args:
        tools: The catalog the registry was given or built.

    Raises:
        HarborInvariantError: A tool's capability is not ``read``; the message names it.
    """
    not_read = sorted(tool.spec.name for tool in tools if tool.spec.capability != _READ_CAPABILITY)
    if not_read:
        raise HarborInvariantError(
            f"MCP serves read tools only; not a read tool: {', '.join(not_read)}"
        )


def _clamped(top_k: int, policy: McpToolPolicy, limits: dict[str, int | float]) -> int:
    """Return ``top_k`` under the policy ceiling and the tool's ``top_k`` limit."""
    return int(min(top_k, policy.max_results, limits.get("top_k", top_k)))


def is_caller_correctable(exc: BaseException) -> bool:
    """Whether ``call_tool`` refused ``exc`` before the tool itself ran.

    Such a refusal keeps its exception type, so the audit record and the HTTP
    status mapping are unchanged.
    """
    return getattr(exc, _CALLER_CORRECTABLE, False) is True


def _caller_correctable[E: Exception](exc: E) -> E:
    """Mark ``exc`` as a refusal the caller can correct, and return it."""
    setattr(exc, _CALLER_CORRECTABLE, True)
    return exc


def _refused(exc: BaseException) -> bool:
    """Whether ``exc`` refused the call, rather than failed it; an outage is a failure."""
    return is_caller_correctable(exc) or access_outcome(exc) in _CALLER_REFUSALS


def _stripped_tenant(arguments: Mapping[str, object] | None) -> dict[str, object]:
    """Copy the arguments with a string ``tenant_id`` stripped, so every check sees one value.

    A tenant that holds an invisible or control character is kept as sent, so the access
    request refuses it instead of stripping a trailing line break or separator away.
    """
    payload = dict(arguments or {})
    tenant = payload.get(_TENANT_ARGUMENT)
    if isinstance(tenant, str) and not has_invisible_character(tenant):
        payload[_TENANT_ARGUMENT] = tenant.strip()
    return payload


def _declares_tenant(spec: ToolSpec) -> bool:
    """Whether the tool's input schema takes a ``tenant_id``."""
    properties = spec.input_schema.get("properties")
    return isinstance(properties, dict) and _TENANT_ARGUMENT in properties


def _call_tenant(spec: ToolSpec, context: ToolInvocationContext) -> str | None:
    """Return the tenant a call reads: the context's for a tool that takes one, else none."""
    return str(context.access.tenant_id) if _declares_tenant(spec) else None


def _principal(caller: CallerAccess | None, context: ToolInvocationContext | None) -> str:
    """Return who to audit a refused call under: the context's principal, else the caller's."""
    if context is not None:
        return context.access.principal_id
    return caller.caller.principal_id if caller is not None else UNAUTHENTICATED_PRINCIPAL


def _home_tenant(caller: CallerAccess | None, context: ToolInvocationContext | None) -> str | None:
    """Return the tenant to label a refused call with: the context's, else the caller's own."""
    if context is not None:
        return str(context.access.tenant_id)
    return str(caller.caller.tenant_id) if caller is not None else None
