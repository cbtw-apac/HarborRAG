"""The synthetic canary world used by tests and the canary reset command.

Never used by production data paths. The corpus is declarative: it holds frozen values and pure
derivations of IDs and texts, and does no I/O. People are synthetic and use ``example.com``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from harborrag_core.contracts.errors import CanaryRefusal, CanaryResetRefusedError
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId, ProjectId, SourceId, TenantId
from harborrag_core.security.grants import CallerKind, GrantRole, ResourceRef

TEST_TENANT_PREFIX = "CANARY-"
CANARY_ISSUED_AT = datetime(2026, 1, 1, tzinfo=UTC)
CANARY_DOCUMENT_NAME = "canary.md"
STALE_EMPLOYEES_TOKEN = "CANARY-EMPLOYEES-SUPERSEDED"
"""Found only in the superseded version of the EMPLOYEES source's canary document."""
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
class CanaryAdmin:
    """The first admin of one test tenant, which the canary reset bootstraps.

    Attributes:
        tenant_id: Tenant the admin administers.
        name: The admin's user name.
        email: The admin's address.
        group_name: Group the bootstrap creates for the admin and grants the tenant admin role.
    """

    tenant_id: str
    name: str
    email: str
    group_name: str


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
    """Tenants, their admins and content, grants, keys and expected access.

    Attributes:
        tenants: Test tenants.
        projects: Projects of those tenants.
        sources: Sources of those projects.
        groups: Access groups.
        grants: Grants held by the groups.
        keys: API keys.
        documents: Documents of the sources.
        expected: What each key must and must not find.
        admins: The first admin of each tenant, which the canary reset bootstraps.
        extra_sources: Sources a test may add and the canary reset removes. Their tokens are
            in no expected set.
    """

    tenants: tuple[CanaryTenant, ...]
    projects: tuple[CanaryProject, ...]
    sources: tuple[CanarySource, ...]
    groups: tuple[CanaryGroup, ...]
    grants: tuple[CanaryGrant, ...]
    keys: tuple[CanaryKey, ...]
    documents: tuple[CanaryDocument, ...]
    expected: tuple[ExpectedAccess, ...]
    admins: tuple[CanaryAdmin, ...] = ()
    extra_sources: tuple[CanarySource, ...] = ()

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
    """Derive the source scope of every document of canary source ``source_key``."""
    return f"canary-{source_key}"


def canary_document_id(document: CanaryDocument) -> DocumentId:
    """Derive the document ID of a canary document."""
    return DocumentId(f"doc_canary_{document.source_key}_{document.name}")


def canary_version_id(document: CanaryDocument, number: int) -> DocumentVersionId:
    """Derive the ID of version ``number`` of a canary document, counting from 1."""
    return DocumentVersionId(f"ver_canary_{document.source_key}_{document.name}_{number}")


def canary_superseded_text(document: CanaryDocument, number: int) -> str:
    """Return the text of a document's superseded version ``number``: the stale token.

    Args:
        document: A corpus document with superseded versions.
        number: The version, counting from 1, below the active one.

    Returns:
        The version's text, which names no live canary token.
    """
    return (
        f"Superseded version {number} of {document.name} of source {document.source_key}: "
        f"{STALE_EMPLOYEES_TOKEN}."
    )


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


TENANT_A = "CANARY-TENANT-A"
TENANT_B = "CANARY-TENANT-B"
PROJECT_A = "canary-project-a"
PROJECT_INTERNAL = "canary-internal-eng"
PROJECT_B = "canary-project-b"

_SOURCES = (
    CanarySource("employees", PROJECT_A, "CANARY-EMPLOYEES"),
    CanarySource("recruiting", PROJECT_A, "CANARY-RECRUITING"),
    CanarySource("tech", PROJECT_A, "CANARY-TECH"),
    CanarySource("finance", PROJECT_A, "CANARY-NOGRANT"),
    CanarySource("arch", PROJECT_INTERNAL, "CANARY-ARCH"),
    CanarySource("tenantb", PROJECT_B, "CANARY-TENANTB"),
)

_ALL_CANARIES = frozenset(source.canary for source in _SOURCES)


def canary_documents(source: CanarySource) -> tuple[CanaryDocument, ...]:
    """Return the canary document and the ordinary notes of ``source``.

    Only the EMPLOYEES canary document has a superseded version.
    """
    canary = CanaryDocument(
        source.key,
        CANARY_DOCUMENT_NAME,
        f"Canary document of source {source.key}: {source.canary}.",
        is_canary=True,
        superseded_versions=1 if source.key == "employees" else 0,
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
    tenants=(CanaryTenant(TENANT_A), CanaryTenant(TENANT_B)),
    projects=(
        CanaryProject(PROJECT_A, "Project A", TENANT_A),
        CanaryProject(PROJECT_INTERNAL, "Internal engineering", TENANT_A),
        CanaryProject(PROJECT_B, "Project B", TENANT_B),
    ),
    sources=_SOURCES,
    groups=(
        CanaryGroup("HR", TENANT_A),
        CanaryGroup("Recruitment", TENANT_A),
        CanaryGroup("Engineering", TENANT_A),
        CanaryGroup("B-Staff", TENANT_B),
        CanaryGroup("ACL-Admins", TENANT_A),
        CanaryGroup("Workflow-Service", TENANT_A),
    ),
    grants=(
        CanaryGrant("HR", GrantRole.READER, TENANT_A, source_key="employees"),
        CanaryGrant("HR", GrantRole.READER, TENANT_A, source_key="recruiting"),
        CanaryGrant("Recruitment", GrantRole.READER, TENANT_A, source_key="recruiting"),
        CanaryGrant("Engineering", GrantRole.READER, TENANT_A, source_key="tech"),
        CanaryGrant("Engineering", GrantRole.READER, TENANT_A, project_key=PROJECT_INTERNAL),
        CanaryGrant("B-Staff", GrantRole.READER, TENANT_B),
        CanaryGrant("ACL-Admins", GrantRole.ADMIN, TENANT_A),
        CanaryGrant("Workflow-Service", GrantRole.READER, TENANT_A, source_key="tech"),
    ),
    keys=(
        CanaryKey(
            "hr.user", CallerKind.USER, TENANT_A, ("HR", "Recruitment"), "hr.user@example.com"
        ),
        CanaryKey("eng.user", CallerKind.USER, TENANT_A, ("Engineering",), "eng.user@example.com"),
        CanaryKey(
            "tenantb.user", CallerKind.USER, TENANT_B, ("B-Staff",), "tenantb.user@example.com"
        ),
        CanaryKey("acl.admin", CallerKind.USER, TENANT_A, ("ACL-Admins",), "acl.admin@example.com"),
        CanaryKey("nogroup.user", CallerKind.USER, TENANT_A, (), "nogroup.user@example.com"),
        CanaryKey("workflow.service", CallerKind.SERVICE, TENANT_A, ("Workflow-Service",)),
    ),
    documents=tuple(document for source in _SOURCES for document in canary_documents(source)),
    expected=(
        _expect("hr.user", "CANARY-EMPLOYEES", "CANARY-RECRUITING"),
        _expect("eng.user", "CANARY-TECH", "CANARY-ARCH"),
        _expect("tenantb.user", "CANARY-TENANTB"),
        _expect(
            "acl.admin",
            "CANARY-EMPLOYEES",
            "CANARY-RECRUITING",
            "CANARY-TECH",
            "CANARY-NOGRANT",
            "CANARY-ARCH",
        ),
        _expect("nogroup.user"),
        _expect("workflow.service", "CANARY-TECH"),
    ),
    admins=(
        CanaryAdmin(TENANT_A, "acl.admin", "acl.admin@example.com", "ACL-Admins"),
        CanaryAdmin(TENANT_B, "tenantb.admin", "tenantb.admin@example.com", "B-Admins"),
    ),
    extra_sources=(CanarySource("extra", PROJECT_INTERNAL, "CANARY-EXTRA"),),
)


def is_test_tenant(tenant_id: str, corpus: CanaryCorpus = CANARY_CORPUS) -> bool:
    """Tell whether ``tenant_id`` is a reserved test tenant of the corpus."""
    return tenant_id.startswith(TEST_TENANT_PREFIX) and any(
        tenant.tenant_id == tenant_id for tenant in corpus.tenants
    )


def require_test_tenant(tenant_id: str, corpus: CanaryCorpus = CANARY_CORPUS) -> TenantId:
    """Return ``tenant_id`` if it is a test tenant of the corpus, or refuse it.

    Args:
        tenant_id: Tenant a canary write or read would touch.
        corpus: The definition whose test tenants are allowed.

    Returns:
        The tenant ID.

    Raises:
        CanaryResetRefusedError: ``NOT_A_TEST_TENANT``; the tenant lacks the test prefix or
            is not a tenant of the corpus.
    """
    if not is_test_tenant(tenant_id, corpus):
        raise CanaryResetRefusedError(CanaryRefusal.NOT_A_TEST_TENANT, tenant_id=tenant_id)
    return TenantId(tenant_id)
