"""The synthetic canary world used by tests and the canary reset command.

Never used by production data paths. The corpus is declarative: it holds frozen values and pure ID
derivations, and does no I/O. People are synthetic and use ``example.com``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from harborrag_core.schemas.ids import DocumentId, DocumentVersionId, ProjectId, SourceId, TenantId
from harborrag_core.security.grants import CallerKind, GrantRole, ResourceRef

TEST_TENANT_PREFIX = "CANARY-"
CANARY_ISSUED_AT = datetime(2026, 1, 1, tzinfo=UTC)
CANARY_DOCUMENT_NAME = "canary.md"
NOTE_DOCUMENT_NAMES = ("note-1.md", "note-2.md")


@dataclass(frozen=True)
class CanaryTenant:
    """A test tenant.

    Attributes:
        tenant_id: Tenant ID, starting with ``TEST_TENANT_PREFIX``.
    """

    tenant_id: str


@dataclass(frozen=True)
class CanaryProject:
    """A project of one test tenant.

    Attributes:
        key: Project key, used as the project ID.
        display_name: Name shown to people.
        tenant_id: Tenant that owns the project.
    """

    key: str
    display_name: str
    tenant_id: str


@dataclass(frozen=True)
class CanarySource:
    """A source of one project that holds one canary token.

    Attributes:
        key: Source key.
        project_key: Project that owns the source.
        canary: Token found only in this source's canary document.
        citation_uri: Link every chunk of the source's documents cites, as stored; ``None``
            for a synthetic page of each document.
    """

    key: str
    project_key: str
    canary: str
    citation_uri: str | None = None


@dataclass(frozen=True)
class CanaryGroup:
    """An access group of one test tenant.

    Attributes:
        name: Group name.
        tenant_id: Tenant the group belongs to.
    """

    name: str
    tenant_id: str


@dataclass(frozen=True)
class CanaryGrant:
    """A role a group holds on a tenant, a project or one source.

    Attributes:
        group_name: Group that holds the role.
        role: Role the group holds.
        tenant_id: Tenant the target sits in.
        project_key: Target project, or ``None`` for a tenant grant.
        source_key: Target source, or ``None`` for a tenant or project grant.
    """

    group_name: str
    role: GrantRole
    tenant_id: str
    project_key: str | None = None
    source_key: str | None = None


@dataclass(frozen=True)
class CanaryKey:
    """An API key of a person or a service group.

    Attributes:
        name: Key name, also the user's name for a personal key.
        kind: Personal key (``USER``) or service key (``SERVICE``).
        tenant_id: Tenant the owner belongs to.
        group_names: Groups of the owner; a service key has exactly one.
        email: Owner's address, or ``None`` for a service key.
    """

    name: str
    kind: CallerKind
    tenant_id: str
    group_names: tuple[str, ...]
    email: str | None = None


@dataclass(frozen=True)
class CanaryDocument:
    """A document and the number of superseded versions before its active one.

    Attributes:
        source_key: Source that holds the document.
        name: File name, unique inside the source.
        text: Synthetic content.
        is_canary: The document carries the source's canary token.
        superseded_versions: Versions before the active one; the active one is the last.
    """

    source_key: str
    name: str
    text: str
    is_canary: bool = False
    superseded_versions: int = 0


@dataclass(frozen=True)
class ExpectedAccess:
    """The canaries one key must and must not find.

    Attributes:
        key_name: Key the expectation is about.
        must_find: Canary tokens the key finds.
        never_find: Canary tokens the key never finds.
    """

    key_name: str
    must_find: frozenset[str]
    never_find: frozenset[str]


@dataclass(frozen=True)
class CanaryCorpus:
    """Tenants, projects, sources, groups, grants, keys, documents and expected access.

    Attributes:
        tenants: Test tenants.
        projects: Projects of those tenants.
        sources: Sources of those projects.
        groups: Access groups.
        grants: Grants held by the groups.
        keys: API keys.
        documents: Documents of the sources.
        expected: What each key must and must not find.
    """

    tenants: tuple[CanaryTenant, ...]
    projects: tuple[CanaryProject, ...]
    sources: tuple[CanarySource, ...]
    groups: tuple[CanaryGroup, ...]
    grants: tuple[CanaryGrant, ...]
    keys: tuple[CanaryKey, ...]
    documents: tuple[CanaryDocument, ...]
    expected: tuple[ExpectedAccess, ...]

    def project(self, key: str) -> CanaryProject:
        """Return the project with this key."""
        return next(project for project in self.projects if project.key == key)

    def source(self, key: str) -> CanarySource:
        """Return the source with this key."""
        return next(source for source in self.sources if source.key == key)

    def key(self, name: str) -> CanaryKey:
        """Return the key with this name."""
        return next(key for key in self.keys if key.name == name)

    def group(self, name: str) -> CanaryGroup:
        """Return the group with this name."""
        return next(group for group in self.groups if group.name == name)


def canary_project_id(project_key: str) -> ProjectId:
    """Derive the project ID of a canary project."""
    return ProjectId(project_key)


def canary_source_id(source_key: str) -> SourceId:
    """Derive the source ID of a canary source."""
    return SourceId(f"src_canary_{source_key}")


def canary_source_scope_id(source_key: str) -> str:
    """Derive the source scope every document of the canary source ``source_key`` belongs to."""
    return f"canary-{source_key}"


def canary_document_id(document: CanaryDocument) -> DocumentId:
    """Derive the document ID of a canary document."""
    return DocumentId(f"doc_canary_{document.source_key}_{document.name}")


def canary_version_id(document: CanaryDocument, number: int) -> DocumentVersionId:
    """Derive the ID of version ``number`` of a canary document, counting from 1."""
    return DocumentVersionId(f"ver_canary_{document.source_key}_{document.name}_{number}")


def grant_target(corpus: CanaryCorpus, grant: CanaryGrant) -> ResourceRef:
    """Return the tenant, project or source a canary grant names."""
    project_key = grant.project_key
    if grant.source_key is not None:
        project_key = corpus.source(grant.source_key).project_key
    return ResourceRef(
        TenantId(grant.tenant_id),
        None if project_key is None else canary_project_id(project_key),
        None if grant.source_key is None else canary_source_id(grant.source_key),
    )


CBTW = "CANARY-CBTW"
TENANT_B = "CANARY-TENANT-B"
PROJECT_A = "canary-project-a"
PROJECT_INTERNAL = "canary-internal-eng"
PROJECT_B = "canary-project-b"

_SOURCES = (
    CanarySource("cpm", PROJECT_A, "CANARY-CPM"),
    CanarySource("rhr", PROJECT_A, "CANARY-RHR"),
    CanarySource("tech", PROJECT_A, "CANARY-TECH"),
    CanarySource("finance", PROJECT_A, "CANARY-NOGRANT"),
    CanarySource("arch", PROJECT_INTERNAL, "CANARY-ARCH"),
    CanarySource("tenantb", PROJECT_B, "CANARY-TENANTB"),
)

_ALL_CANARIES = frozenset(source.canary for source in _SOURCES)


def _documents_of(source: CanarySource) -> tuple[CanaryDocument, ...]:
    canary = CanaryDocument(
        source.key,
        CANARY_DOCUMENT_NAME,
        f"Canary document of source {source.key}: {source.canary}.",
        is_canary=True,
        superseded_versions=1 if source.key == "cpm" else 0,
    )
    notes = tuple(
        CanaryDocument(source.key, name, f"Ordinary note {name} of source {source.key}.")
        for name in NOTE_DOCUMENT_NAMES
    )
    return (canary, *notes)


def _expect(key_name: str, *canaries: str) -> ExpectedAccess:
    found = frozenset(canaries)
    return ExpectedAccess(key_name, found, _ALL_CANARIES - found)


CANARY_CORPUS = CanaryCorpus(
    tenants=(CanaryTenant(CBTW), CanaryTenant(TENANT_B)),
    projects=(
        CanaryProject(PROJECT_A, "AUTA", CBTW),
        CanaryProject(PROJECT_INTERNAL, "Internal engineering", CBTW),
        CanaryProject(PROJECT_B, "Project B", TENANT_B),
    ),
    sources=_SOURCES,
    groups=(
        CanaryGroup("HR", CBTW),
        CanaryGroup("Recruitment", CBTW),
        CanaryGroup("Engineering", CBTW),
        CanaryGroup("B-Staff", TENANT_B),
        CanaryGroup("ACL-Admins", CBTW),
        CanaryGroup("Workflow-Service", CBTW),
    ),
    grants=(
        CanaryGrant("HR", GrantRole.READER, CBTW, source_key="cpm"),
        CanaryGrant("HR", GrantRole.READER, CBTW, source_key="rhr"),
        CanaryGrant("Recruitment", GrantRole.READER, CBTW, source_key="rhr"),
        CanaryGrant("Engineering", GrantRole.READER, CBTW, source_key="tech"),
        CanaryGrant("Engineering", GrantRole.READER, CBTW, project_key=PROJECT_INTERNAL),
        CanaryGrant("B-Staff", GrantRole.READER, TENANT_B),
        CanaryGrant("ACL-Admins", GrantRole.ADMIN, CBTW),
        CanaryGrant("Workflow-Service", GrantRole.READER, CBTW, source_key="tech"),
    ),
    keys=(
        CanaryKey("hr.user", CallerKind.USER, CBTW, ("HR", "Recruitment"), "hr.user@example.com"),
        CanaryKey("eng.user", CallerKind.USER, CBTW, ("Engineering",), "eng.user@example.com"),
        CanaryKey(
            "tenantb.user", CallerKind.USER, TENANT_B, ("B-Staff",), "tenantb.user@example.com"
        ),
        CanaryKey("acl.admin", CallerKind.USER, CBTW, ("ACL-Admins",), "acl.admin@example.com"),
        CanaryKey("nogroup.user", CallerKind.USER, CBTW, (), "nogroup.user@example.com"),
        CanaryKey("workflow.service", CallerKind.SERVICE, CBTW, ("Workflow-Service",)),
    ),
    documents=tuple(document for source in _SOURCES for document in _documents_of(source)),
    expected=(
        _expect("hr.user", "CANARY-CPM", "CANARY-RHR"),
        _expect("eng.user", "CANARY-TECH", "CANARY-ARCH"),
        _expect("tenantb.user", "CANARY-TENANTB"),
        _expect(
            "acl.admin",
            "CANARY-CPM",
            "CANARY-RHR",
            "CANARY-TECH",
            "CANARY-NOGRANT",
            "CANARY-ARCH",
        ),
        _expect("nogroup.user"),
        _expect("workflow.service", "CANARY-TECH"),
    ),
)


def is_test_tenant(tenant_id: str, corpus: CanaryCorpus = CANARY_CORPUS) -> bool:
    """Tell whether ``tenant_id`` is a reserved test tenant of the corpus."""
    return tenant_id.startswith(TEST_TENANT_PREFIX) and any(
        tenant.tenant_id == tenant_id for tenant in corpus.tenants
    )
