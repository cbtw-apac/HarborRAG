"""Connection import from YAML.

A legacy entry's key becomes its ``source_key`` (and ``connection_id`` when the
key is a valid id), so documents ingested before the upgrade keep their ids. An
entry that fails its schema, or names an unset environment variable, is still
imported, with status ``error`` and its field issues, so nothing is lost. An
entry that cannot become a connection at all, such as a key with a space or a
malformed ``secret_ref``, is listed as invalid and the others still import.
Logs carry IDs and counts, never an entry's settings or the text of its issues.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

import yaml

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import (
    HarborConflictError,
    HarborImmutableFieldError,
    HarborPreconditionFailedError,
)
from harborrag_core.domain.connection import (
    CONNECTION_ID_PATTERN,
    Connection,
    ConnectionBuilder,
    slugify_connection_id,
)
from harborrag_core.domain.project import Project
from harborrag_core.domain.settings import WorkspaceSettings
from harborrag_core.observability.log_events import FailureKind, log_event, log_failure
from harborrag_core.ports.control_plane import (
    ConnectionRepositoryPort,
    ProjectRepositoryPort,
    SettingsRepositoryPort,
)
from harborrag_core.security.secret_refs import (
    REFERENCE_KEY,
    SecretRef,
    StoredSecret,
    all_refs,
)

from .models import ConnectionValidationError, FieldIssue, SourceTypeSpec, source_types
from .parsing import parse_connector_definitions
from .providers import coerce_config_values
from .schemas import ConnectorDefinition

logger = logging.getLogger("harborrag.runtime.config.connectors.importing")

DEFAULT_PROJECT_ID = "default"
IMPORT_MARKER_KEY = "connections_import"
IMPORT_ACTOR = "import"
_RUNNING, _DONE, _FAILED = "running", "done", "failed"

ChangeAction = Literal["create", "update", "unchanged", "skip", "invalid"]


@dataclass(frozen=True, slots=True)
class ImportChange:
    """What the import will do with one entry."""

    action: ChangeAction
    source_key: str
    project_id: str
    connection_id: str
    source_type: str | None = None
    reason: str | None = None
    connection: Connection | None = None

    def as_dict(self) -> dict[str, Any]:
        """Return the change without the connection it would write."""
        return {
            "action": self.action,
            "source_key": self.source_key,
            "project_id": self.project_id,
            "connection_id": self.connection_id,
            "source_type": self.source_type,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ImportPlan:
    """Every change an import would make, ready to inspect before ``apply``."""

    tenant_id: str
    changes: tuple[ImportChange, ...]
    projects_to_create: tuple[str, ...] = ()

    @property
    def writes(self) -> tuple[ImportChange, ...]:
        """Changes that create or update a connection."""
        return tuple(change for change in self.changes if change.action in {"create", "update"})

    def summary(self) -> dict[str, int]:
        """Return the count of changes per action."""
        counts: dict[str, int] = {}
        for change in self.changes:
            counts[change.action] = counts.get(change.action, 0) + 1
        return counts


@dataclass(frozen=True, slots=True)
class ImportResult:
    """What ``apply`` wrote."""

    created: int = 0
    updated: int = 0
    projects_created: tuple[str, ...] = field(default_factory=tuple)


class ConnectionImportService:
    """Plan and apply connection documents for one tenant at a time.

    Args:
        projects: Project store.
        connections: Connection store.
        environ: Environment the legacy ``environment`` entries read; the process
            environment when omitted.
    """

    def __init__(
        self,
        *,
        projects: ProjectRepositoryPort,
        connections: ConnectionRepositoryPort,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._projects = projects
        self._connections = connections
        self._environ = os.environ if environ is None else environ

    async def plan(
        self,
        document: str | Mapping[str, Any],
        *,
        tenant_id: str,
        base_directory: Path | None = None,
    ) -> ImportPlan:
        """List what importing ``document`` would change; nothing is written.

        Args:
            document: YAML text or its parsed mapping, legacy v1 or export format.
            tenant_id: Tenant the connections belong to.
            base_directory: Directory relative local paths resolve against.

        Returns:
            One change per entry, plus the projects that would be created.

        Raises:
            ValueError: The document is neither format.
        """
        raw = yaml.safe_load(document) if isinstance(document, str) else document
        if not isinstance(raw, Mapping):
            raise ValueError("connection document must be a mapping")
        if isinstance(raw.get("connections"), list):
            desired = [self._from_export(entry, tenant_id) for entry in raw["connections"]]
        elif isinstance(raw.get("connectors"), Mapping):
            desired = self._from_legacy(raw["connectors"], tenant_id, base_directory or Path.cwd())
        else:
            raise ValueError("expected a 'connectors' mapping or a 'connections' list")
        changes = tuple([await self._compare(change) for change in desired])
        missing_projects = sorted(
            {
                change.project_id
                for change in changes
                if change.action == "create"
                and await self._projects.get(change.project_id, tenant_ids=frozenset({tenant_id}))
                is None
            }
        )
        return ImportPlan(tenant_id, changes, tuple(missing_projects))

    async def apply(self, plan: ImportPlan) -> ImportResult:
        """Create missing projects, then write every create and update of ``plan``.

        A row another process wrote first, such as a second worker running the
        same first-start import, counts as already done. When a write fails, the
        projects this call created that still hold no connection are removed
        before the error propagates.
        """
        created_projects = await self._create_projects(plan)
        try:
            created, updated = await self._write_connections(plan)
        except Exception:
            await self._remove_empty_projects(plan.tenant_id, created_projects)
            raise
        log_event(
            logger,
            "config.connection_import_applied",
            tenant_id=plan.tenant_id,
            created_count=created,
            updated_count=updated,
            created_project_count=len(plan.projects_to_create),
        )
        return ImportResult(created, updated, plan.projects_to_create)

    async def _create_projects(self, plan: ImportPlan) -> list[str]:
        """Create the plan's missing projects.

        Args:
            plan: The plan being applied.

        Returns:
            The projects this call created, without those another process created first.

        Raises:
            HarborConflictError: Another tenant has a project with the same ID, so the
                plan's connections cannot be written into it.
        """
        created: list[str] = []
        scope = frozenset({plan.tenant_id})
        for project_id in plan.projects_to_create:
            try:
                await self._projects.create(
                    Project(
                        id=project_id,
                        name=project_id.capitalize(),
                        collection=project_id,
                        tenant_id=plan.tenant_id,
                    )
                )
            except (HarborConflictError, HarborPreconditionFailedError):
                if await self._projects.get(project_id, tenant_ids=scope) is None:
                    raise
                log_event(
                    logger,
                    "config.connection_import_project_exists",
                    tenant_id=plan.tenant_id,
                    project_id=project_id,
                )
            else:
                created.append(project_id)
        return created

    async def _write_connections(self, plan: ImportPlan) -> tuple[int, int]:
        """Write every create and update of ``plan``; return how many of each."""
        created = updated = 0
        for change in plan.writes:
            if change.connection is None:
                continue
            try:
                await self._connections.put(change.connection)
            except HarborImmutableFieldError as refused:
                log_event(
                    logger,
                    "config.connection_import_immutable_field",
                    tenant_id=plan.tenant_id,
                    project_id=change.project_id,
                    connection_id=change.connection_id,
                    field_code=refused.details.get("field"),
                )
                continue
            except (HarborConflictError, HarborPreconditionFailedError):
                log_event(
                    logger,
                    "config.connection_import_connection_exists",
                    tenant_id=plan.tenant_id,
                    project_id=change.project_id,
                    connection_id=change.connection_id,
                )
                continue
            if change.action == "create":
                created += 1
            else:
                updated += 1
        return created, updated

    async def _remove_empty_projects(self, tenant_id: str, project_ids: list[str]) -> None:
        """Delete each of ``project_ids`` that holds no connection; never raises."""
        scope = frozenset({tenant_id})
        for project_id in project_ids:
            try:
                held, _ = await self._connections.list(
                    tenant_ids=scope, project_id=project_id, limit=1
                )
                if not held:
                    await self._projects.delete(project_id, tenant_ids=scope)
            except Exception as error:  # noqa: BLE001 - the write failure is the error to report
                log_failure(
                    logger,
                    "config.connection_import_cleanup_failed",
                    error,
                    FailureKind.EXPECTED,
                    tenant_id=tenant_id,
                    project_id=project_id,
                )

    async def refresh_environment(self, path: Path, *, tenant_id: str) -> int:
        """Refresh environment fields on connections still owned by the YAML import."""
        if not path.is_file():
            return 0
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
            logger.warning("config.connector_refresh_unreadable")
            return 0
        raw = document.get("connectors") if isinstance(document, Mapping) else None
        if not isinstance(raw, Mapping):
            return 0
        definitions, errors = _legacy_definitions(raw, path.parent)
        if errors:
            logger.warning("config.connector_refresh_invalid count=%d", len(errors))
        updated = 0
        for name, definition in definitions.items():
            if not definition.enabled or not (
                definition.setting_environment or definition.secret_environment
            ):
                continue
            if await self._refresh_connection(tenant_id, _legacy_project(raw[name]), definition):
                updated += 1
        return updated

    async def _refresh_connection(
        self, tenant_id: str, project_id: str, definition: ConnectorDefinition
    ) -> bool:
        """Isolate invalid rows while allowing database failures to reach the startup handler."""
        name = definition.name
        try:
            current = await self._connections.get_by_source_key(
                tenant_id=tenant_id, source_key=name
            )
        except (ValueError, TypeError):
            logger.warning("config.connector_refresh_invalid_row source_key=%s", name)
            return False
        if current is None or not _import_managed(current):
            return False
        if current.project_id != project_id:
            logger.warning("config.connector_refresh_project_mismatch source_key=%s", name)
            return False
        try:
            change = self._environment_update(current, definition)
        except (ValueError, ConnectionValidationError):
            logger.warning("config.connector_refresh_invalid source_key=%s", name)
            return False
        if change is None:
            return False
        try:
            await self._connections.put(
                change, expected_version=current.version, expected_status=current.status
            )
        except HarborPreconditionFailedError:
            logger.info("config.connector_refresh_concurrent_edit source_key=%s", name)
            return False
        return True

    def _environment_update(
        self, current: Connection, definition: ConnectorDefinition
    ) -> Connection | None:
        """Merge only mapped fields and keep the original secret references and metadata."""
        spec = source_types.get(definition.provider)
        if spec.source_type != current.source_type:
            return None
        flat, missing = self._flat_values(spec, definition)
        if missing:
            logger.warning("config.connector_refresh_incomplete source_key=%s", current.source_key)
            return None
        fields = set(definition.setting_environment) | set(definition.secret_environment)
        credentials, config, tuning = spec.split_flat({k: flat[k] for k in fields if k in flat})
        credentials.pop("method", None)
        for key, value in current.credentials.items():
            stored = StoredSecret.from_json(value)
            if stored is not None:
                if credentials.pop(key, None) != {REFERENCE_KEY: stored.ref.value}:
                    return None
        if any(isinstance(value, Mapping) for value in credentials.values()):
            return None
        validated = spec.validate(
            {**current.credentials, **credentials},
            {**current.config, **config},
            {**current.tuning, **tuning},
        )
        # A reference alone cannot authorize sending its secret to a new destination.
        if any(
            validated.credentials.get(key) != current.credentials.get(key) for key in spec.endpoints
        ):
            logger.warning(
                "config.connector_refresh_endpoint_changed "
                "run harborrag connections update %s with the endpoint and a fresh credential",
                current.ref,
            )
            return None
        updated = (
            ConnectionBuilder.from_existing(current)
            .credentials(validated.credentials)
            .config(validated.config)
            .tuning(validated.tuning)
            .actor(IMPORT_ACTOR)
            .build()
        )
        if _same_content(current, updated):
            return None
        if current.status == "needs_reauth":
            return updated
        return replace(updated, status="active", status_detail=None)

    def _from_legacy(
        self, raw: Mapping[str, Any], tenant_id: str, base_directory: Path
    ) -> list[ImportChange]:
        """Turn legacy ``connectors`` entries into desired connections."""
        projects = {
            str(name): _legacy_project(entry)
            for name, entry in raw.items()
            if isinstance(entry, Mapping)
        }
        definitions, errors = _legacy_definitions(raw, base_directory)
        changes = [
            _invalid(str(name), projects.get(str(name), DEFAULT_PROJECT_ID), str(error))
            for name, error in errors.items()
        ]
        for name, definition in definitions.items():
            project_id = projects.get(name, DEFAULT_PROJECT_ID)
            if not definition.enabled:
                changes.append(
                    ImportChange("skip", name, project_id, _connection_id(name), reason="disabled")
                )
                continue
            try:
                changes.append(self._desired(tenant_id, project_id, name, definition))
            except ValueError as error:
                changes.append(_invalid(name, project_id, str(error)))
        return changes

    def _desired(
        self, tenant_id: str, project_id: str, name: str, definition: ConnectorDefinition
    ) -> ImportChange:
        """Build the connection one legacy entry describes; problems become field issues."""
        spec = source_types.get(definition.provider)
        flat, missing = self._flat_values(spec, definition)
        credentials, config, tuning = spec.split_flat(flat)
        return self._validated(
            tenant_id=tenant_id,
            project_id=project_id,
            source_key=name,
            connection_id=_connection_id(name),
            spec=spec,
            name=name,
            parts=(credentials, config, tuning),
            issues=[
                FieldIssue(
                    _field_path(spec, field_name), f"environment variable {variable} is not set"
                )
                for field_name, variable in missing
            ],
        )

    def _flat_values(
        self, spec: SourceTypeSpec, definition: ConnectorDefinition
    ) -> tuple[dict[str, Any], list[tuple[str, str]]]:
        """Return an entry's dataclass keywords and the environment variables it lacks.

        Environment values are read now; secrets stay ``env:`` references.
        """
        values: dict[str, Any] = dict(definition.settings)
        from_environment: set[str] = set()
        missing: list[tuple[str, str]] = []
        secret_fields = source_types.secret_dataclass_fields(spec.source_type)
        references = {
            name: variable
            for name, variable in definition.secret_environment.items()
            if name in secret_fields
        }
        read = {
            **definition.setting_environment,
            **{
                name: variable
                for name, variable in definition.secret_environment.items()
                if name not in secret_fields
            },
        }
        for name, variable in read.items():
            if self._environ.get(variable, "").strip():
                values[name] = self._environ[variable]
                from_environment.add(name)
            else:
                missing.append((name, variable))
        values.update(
            {name: {REFERENCE_KEY: f"env:{variable}"} for name, variable in references.items()}
        )
        if "source_path" in values and isinstance(values["source_path"], str):
            path = Path(values["source_path"]).expanduser()
            if not path.is_absolute():
                base = (
                    Path.cwd() if "source_path" in from_environment else definition.base_directory
                )
                values["source_path"] = str((base / path).resolve())
        factory = source_types.provider_factory(spec.source_type)
        plain = {key: value for key, value in values.items() if not isinstance(value, Mapping)}
        coerced = coerce_config_values(factory, plain)
        for name, item in coerced.items():
            values[name] = _json_ready(item)
            # A delimiter-only environment value can turn a scope filter into "read all".
            if name in from_environment and values[name] == []:
                missing.append((name, read[name]))
                del values[name]
        return values, missing

    def _from_export(self, entry: Mapping[str, Any], tenant_id: str) -> ImportChange:
        """Turn one export entry into a desired connection."""
        source_key = str(entry.get("source_key") or entry.get("connection_id") or "")
        project_id = str(entry.get("project_id") or DEFAULT_PROJECT_ID)
        connection_id = str(entry.get("connection_id") or _connection_id(source_key))
        try:
            spec = source_types.get(str(entry.get("source_type", "")))
        except ConnectionValidationError:
            return _invalid(source_key, project_id, "unknown source type")
        credentials = {
            key: value
            for key, value in dict(entry.get("credentials") or {}).items()
            if not (isinstance(value, Mapping) and "set" in value)
        }
        return self._validated(
            tenant_id=tenant_id,
            project_id=project_id,
            source_key=source_key,
            connection_id=connection_id,
            spec=spec,
            name=str(entry.get("name") or connection_id),
            parts=(credentials, dict(entry.get("config") or {}), dict(entry.get("tuning") or {})),
        )

    def _validated(  # noqa: PLR0913 - the identity and parts of one connection
        self,
        *,
        tenant_id: str,
        project_id: str,
        source_key: str,
        connection_id: str,
        spec: SourceTypeSpec,
        name: str,
        parts: tuple[dict[str, Any], dict[str, Any], dict[str, Any]],
        issues: list[FieldIssue] | None = None,
    ) -> ImportChange:
        """Build the connection to write; one failing its schema keeps status error."""
        credentials, config, tuning = parts
        problems = list(issues or [])
        try:
            validated = spec.validate(credentials, config, tuning)
            credentials, config, tuning = validated.credentials, validated.config, validated.tuning
        except ConnectionValidationError as error:
            problems.extend(error.issues)
        now = utc_now()
        try:
            stored = {
                key: StoredSecret.for_reference(
                    SecretRef.parse(value[REFERENCE_KEY]), now
                ).to_json()
                if isinstance(value, Mapping) and REFERENCE_KEY in value
                else value
                for key, value in credentials.items()
            }
        except ValueError as error:
            return _invalid(source_key, project_id, str(error), connection_id=connection_id)
        builder = (
            ConnectionBuilder.for_new(
                tenant_id=tenant_id, project_id=project_id, connection_id=connection_id
            )
            .source_type(spec.source_type)
            .source_key(source_key)
            .name(name)
            .credentials(stored)
            .config(config)
            .tuning(tuning)
            .secret_refs(all_refs(stored))
            .actor(IMPORT_ACTOR)
        )
        reason = None
        if problems:
            builder.status("error", {"errors": [problem.as_dict() for problem in problems]})
            reason = "; ".join(f"{problem.field}: {problem.issue}" for problem in problems)
        try:
            connection = builder.build(now=now)
        except ValueError as error:
            return _invalid(source_key, project_id, str(error), connection_id=connection_id)
        return ImportChange(
            "create",
            source_key,
            project_id,
            connection_id,
            spec.source_type,
            reason=reason,
            connection=connection,
        )

    async def _compare(self, change: ImportChange) -> ImportChange:
        """Compare a desired connection with the stored one: create, update or unchanged."""
        if change.connection is None:
            return change
        desired = change.connection
        existing = await self._connections.get_by_source_key(
            tenant_id=desired.tenant_id, source_key=desired.source_key
        )
        if existing is None:
            return change
        if _same_content(existing, desired):
            return replace(change, action="unchanged", connection=None)
        updated = (
            ConnectionBuilder.from_existing(existing)
            .name(desired.name)
            .credentials(desired.credentials)
            .config(desired.config)
            .tuning(desired.tuning)
            .secret_refs(desired.secret_refs)
            .actor(IMPORT_ACTOR)
            .build()
        )
        return replace(
            change,
            action="update",
            project_id=existing.project_id,
            connection_id=existing.connection_id,
            connection=updated,
        )


async def import_connectors_once(  # noqa: PLR0913 - the stores and the file it reads once
    path: Path,
    *,
    tenant_id: str,
    projects: ProjectRepositoryPort,
    connections: ConnectionRepositoryPort,
    settings: SettingsRepositoryPort,
    environ: Mapping[str, str] | None = None,
) -> ImportPlan | None:
    """Import ``path`` into ``tenant_id`` once, at the first start of a fresh install.

    It runs only when the file exists and the install holds no project and no
    connection, or when an earlier start stopped part way through the import:
    that one resumes, rows it wrote compare unchanged and the rest are written.
    Every attempt is recorded in the workspace settings, a failed one too, so
    subsequent starts skip this import. Environment refresh runs separately.

    Args:
        path: The ``connectors.yaml`` to import.
        tenant_id: The tenant every connection and project is created in.
        projects: Project store.
        connections: Connection store.
        settings: Workspace settings, where the attempt is recorded.
        environ: Environment the file's ``environment`` entries read.

    A failed import is recorded with its error type, then its error propagates.

    Returns:
        The applied plan, or None when the import did not run.
    """
    workspace = await settings.get()
    marker = workspace.data.get(IMPORT_MARKER_KEY)
    resuming = isinstance(marker, Mapping) and marker.get("status") == _RUNNING
    if (marker is not None and not resuming) or not path.is_file():
        return None
    if not resuming and not await _is_fresh(projects, connections):
        return None
    source = {"source": str(path)}
    workspace = await _record(settings, workspace, {"status": _RUNNING, **source})
    service = ConnectionImportService(projects=projects, connections=connections, environ=environ)
    try:
        plan = await service.plan(
            path.read_text(encoding="utf-8"), tenant_id=tenant_id, base_directory=path.parent
        )
        summary = plan.summary()
        log_event(
            logger,
            "config.connection_import_planned",
            tenant_id=tenant_id,
            config_path=str(path),
            create_count=summary.get("create", 0),
            update_count=summary.get("update", 0),
            unchanged_count=summary.get("unchanged", 0),
            skip_count=summary.get("skip", 0),
            invalid_count=summary.get("invalid", 0),
        )
        result = await service.apply(plan)
    except Exception as error:
        await _record(
            settings, workspace, {"status": _FAILED, **source, "error": type(error).__name__}
        )
        raise
    await _record(
        settings,
        workspace,
        {
            "status": _DONE,
            **source,
            "created": result.created,
            "skipped": summary.get("skip", 0),
            "invalid": summary.get("invalid", 0),
            "errors": sum(1 for change in plan.writes if change.reason),
        },
    )
    return plan


async def _is_fresh(projects: ProjectRepositoryPort, connections: ConnectionRepositoryPort) -> bool:
    """Return whether the install holds no project and no connection in any tenant.

    A project that the listing skips, such as one in tenant ``*``, still counts.
    """
    if await projects.has_any():
        return False
    existing, _ = await connections.list(tenant_ids=None, limit=1)
    return not existing


async def _record(
    settings: SettingsRepositoryPort, workspace: WorkspaceSettings, marker: dict[str, Any]
) -> WorkspaceSettings:
    """Store ``marker`` as the import's record and return the settings written."""
    updated = replace(
        workspace,
        data={**workspace.data, IMPORT_MARKER_KEY: {"at": utc_now().isoformat(), **marker}},
    )
    await settings.put(updated)
    return updated


def _json_ready(value: object) -> object:
    """Return ``value`` with sets and tuples as lists, as connections store them."""
    if isinstance(value, set | frozenset):
        return sorted((_json_ready(item) for item in value), key=str)
    if isinstance(value, list | tuple):
        return [_json_ready(item) for item in value]
    if isinstance(value, Mapping):
        return {key: _json_ready(item) for key, item in value.items()}
    return value


def _field_path(spec: SourceTypeSpec, dataclass_field: str) -> str:
    """Name a dataclass keyword the way validation issues name fields."""
    public = {target: name for name, target in spec.credential_renames.items()}
    name = public.get(dataclass_field, dataclass_field)
    if name in spec.credential_fields:
        return f"credentials.{name}"
    if dataclass_field in spec.tuning_fields:
        return f"advanced.{dataclass_field}"
    return f"config.{dataclass_field}"


def _connection_id(source_key: str) -> str:
    """Return the key itself when it is a valid ``connection_id``, else a slug of it."""
    return (
        source_key
        if CONNECTION_ID_PATTERN.fullmatch(source_key)
        else slugify_connection_id(source_key)
    )


def _invalid(
    source_key: str, project_id: str, reason: str, *, connection_id: str | None = None
) -> ImportChange:
    """Return a change that cannot be applied, with why."""
    return ImportChange(
        "invalid",
        source_key,
        project_id,
        connection_id or _connection_id(source_key),
        reason=reason,
    )


def _import_managed(connection: Connection) -> bool:
    """An operator edit ends import ownership. Deletion takes precedence over refresh."""
    return connection.updated_by == IMPORT_ACTOR and connection.status != "deleting"


def _legacy_project(entry: Mapping[str, Any]) -> str:
    """Resolve the project consistently at first import and during startup refresh."""
    return str(entry.get("project_id") or DEFAULT_PROJECT_ID)


def _legacy_definitions(
    raw: Mapping[str, Any], base_directory: Path
) -> tuple[dict[str, ConnectorDefinition], dict[str, Any]]:
    stripped = {
        name: {key: value for key, value in entry.items() if key != "project_id"}
        if isinstance(entry, Mapping)
        else entry
        for name, entry in raw.items()
    }
    return parse_connector_definitions(stripped, base_directory=base_directory)


def _same_content(existing: Connection, desired: Connection) -> bool:
    """Return whether nothing an import sets differs; secret status stamps are ignored."""
    return (
        existing.source_type == desired.source_type
        and existing.name == desired.name
        and _secret_free(existing.credentials) == _secret_free(desired.credentials)
        and existing.config == desired.config
        and existing.tuning == desired.tuning
        and existing.status == desired.status
    )


def _secret_free(credentials: Mapping[str, Any]) -> dict[str, Any]:
    """Return the credentials with each secret reduced to its reference."""
    return {
        key: stored.ref.value if (stored := StoredSecret.from_json(value)) is not None else value
        for key, value in credentials.items()
    }
