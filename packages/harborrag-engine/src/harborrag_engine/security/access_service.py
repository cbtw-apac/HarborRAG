"""Turns a presented API key into the access context the rules work from.

A key is checked against the permission store, then its context is cached for at
most 60 seconds, so a revoked key or grant stops counting within a minute in every
process; ``forget_key`` drops a key from this process's cache at once. A rejected key is
remembered for a few seconds, and keys not verified lately share a few store reads, so a
flood of bad keys cannot keep the store from everyone else. Nothing here logs or reports
the key or its hash. Search results are re-checked against the permission store before
anything else sees them, and so are the documents a stored answer cites.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from types import MappingProxyType

from harborrag_core.base import utc_now
from harborrag_core.contracts.errors import (
    HarborAuthError,
    HarborNotFoundError,
    HarborValidationError,
    KeyChecksBusyError,
    TenantRequiredError,
)
from harborrag_core.ports.access import LoadedKey, PermissionReader
from harborrag_core.schemas.ids import ApiKeyId, DocumentId, TenantId
from harborrag_core.security.access_rules import (
    FORBIDDEN_MESSAGE,
    INVALID_KEY_MESSAGE,
    NOT_FOUND_MESSAGE,
    Action,
    ActionOutcome,
    CandidateRef,
    DocumentFacts,
    LocatedResources,
    Narrowing,
    action_outcome,
    in_scope,
    narrow,
    required_role,
    scope_for,
)
from harborrag_core.security.api_keys import KEY_ENVIRONMENTS, hash_key, hash_matches, parse_key
from harborrag_core.security.context import AccessContext, AccessScope
from harborrag_core.security.grants import CallerAccess, GrantRole, ResourceRef
from harborrag_engine.security.access_admin_inputs import check_tenant_id
from harborrag_engine.security.decision import (
    AccessTelemetry,
    ContextCache,
    note_caller,
    note_check_cancelled,
    note_check_refusal,
    note_context,
    note_invalid_request,
    report_context_lookup,
)

MAX_CACHE_TTL = timedelta(seconds=60)
REJECTED_KEY_TTL = timedelta(seconds=5)
"""How long a key ID that was unknown, or a stored key that was refused, is not read again."""
VERIFIED_KEY_TTL = timedelta(hours=1)
"""How long after it last passed the check a key reads the store without sharing a place."""
UNVERIFIED_KEY_READS = 3
"""Most store reads at once for keys not verified lately; well below the access pool's size."""
UNVERIFIED_KEY_WAIT = timedelta(seconds=1)
"""Longest a key not verified lately waits for one of the ``UNVERIFIED_KEY_READS`` places."""


@dataclass(frozen=True)
class AccessRequest:
    """What a caller asks to do, and the part of the data it names.

    Attributes:
        action: What the caller wants to do.
        tenant_id: Tenant the request is for; ``None`` means the caller's own tenant, except for
            a caller with an ``all_tenants`` grant, who must name one.
        narrowing: Projects and sources the request is limited to; empty names nothing.
    """

    action: Action
    tenant_id: TenantId | None = None
    narrowing: Narrowing = Narrowing()


class DropReason(StrEnum):
    """Why the final check removed a search candidate."""

    OUT_OF_SCOPE = "out_of_scope"
    NOT_ACTIVE = "not_active"
    UNKNOWN_DOCUMENT = "unknown_document"
    MALFORMED = "malformed"


@dataclass(frozen=True)
class FinalCheck[T]:
    """The candidates that passed the final check and a count of those that did not.

    Attributes:
        kept: Passing candidates, in the order they were given.
        dropped: Number of removed candidates per reason; reasons that did not occur are absent.
    """

    kept: tuple[T, ...]
    dropped: Mapping[DropReason, int]


@dataclass(frozen=True)
class AccessServiceOptions:
    """Settings of the access service.

    Attributes:
        environment: Environment whose keys are accepted: ``dev``, ``staging`` or ``prod``.
        cache_ttl: How long a loaded context is reused; from above zero to 60 seconds.
        cache_size: Most contexts kept; the least recently used one is dropped first.
    """

    environment: str
    cache_ttl: timedelta = MAX_CACHE_TTL
    cache_size: int = 10_000

    def __post_init__(self) -> None:
        """Reject an unknown environment, a cache time above 60 seconds or an empty cache."""
        if self.environment not in KEY_ENVIRONMENTS:
            raise ValueError(f"environment must be one of {', '.join(KEY_ENVIRONMENTS)}")
        if not timedelta(0) < self.cache_ttl <= MAX_CACHE_TTL:
            raise ValueError("cache_ttl must be above zero and at most 60 seconds")
        if self.cache_size < 1:
            raise ValueError("cache_size must be at least 1")


class _TtlCache[V]:
    """A bounded LRU whose entries expire at a monotonic time."""

    def __init__(self, size: int, monotonic: Callable[[], float]) -> None:
        self._size = size
        self._monotonic = monotonic
        self._entries: OrderedDict[str, tuple[float, V]] = OrderedDict()

    def get(self, key: str) -> V | None:
        """Return the live value for ``key`` and mark it recently used."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if expires_at <= self._monotonic():
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return value

    def remaining(self, key: str) -> timedelta:
        """Return how much longer the entry for ``key`` lives; zero when there is none."""
        entry = self._entries.get(key)
        seconds = 0.0 if entry is None else entry[0] - self._monotonic()
        return timedelta(seconds=max(seconds, 0.0))

    def put(self, key: str, value: V, *, lifetime: timedelta) -> None:
        """Store ``value`` for ``lifetime``, dropping the least recently used when full."""
        self._entries[key] = (self._monotonic() + lifetime.total_seconds(), value)
        self._entries.move_to_end(key)
        while len(self._entries) > self._size:
            self._entries.popitem(last=False)

    def discard_where(self, predicate: Callable[[V], bool]) -> None:
        """Remove every entry whose value satisfies ``predicate``."""
        for key in [key for key, (_, value) in self._entries.items() if predicate(value)]:
            del self._entries[key]


class AccessService:
    """Resolves API keys to caller access, with a short cache.

    Args:
        reader: Permission store to load keys, groups and grants from.
        options: Environment and cache settings.
        clock: Wall clock used for key expiry, replaceable in tests.
        monotonic: Monotonic clock used for cache lifetimes, replaceable in tests.
        telemetry: Where each context lookup that returns is timed; ``None`` times nothing.
    """

    def __init__(
        self,
        reader: PermissionReader,
        options: AccessServiceOptions,
        *,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        telemetry: AccessTelemetry | None = None,
    ) -> None:
        self._reader = reader
        self._options = options
        self._clock = clock
        self._telemetry = telemetry
        self._contexts = _TtlCache[CallerAccess](options.cache_size, monotonic)
        self._unknown_key_ids = _TtlCache[str](options.cache_size, monotonic)
        self._rejected_keys = _TtlCache[LoadedKey](options.cache_size, monotonic)
        self._verified_keys = _TtlCache[ApiKeyId](options.cache_size, monotonic)
        self._unverified_reads = asyncio.Semaphore(UNVERIFIED_KEY_READS)
        self._forget_count = 0

    @property
    def cache_ttl(self) -> timedelta:
        """The longest a loaded context is reused, and so how long a revocation may go unseen."""
        return self._options.cache_ttl

    async def context_for_key(self, raw_key: str) -> CallerAccess:
        """Return who the key acts for and what its groups may do.

        The context is reused for up to the cache time, or until the key itself
        expires if that comes first. A key revoked after its context was cached keeps
        working until the entry expires, unless ``forget_key`` drops it in this process.
        Store failures are never cached. A lookup that returns is timed into the telemetry
        as a cache hit or miss. A rejected or failed one is not, since the request's
        decision record carries it. A telemetry failure is logged and never changes the
        answer.

        Args:
            raw_key: The key exactly as the caller presented it.

        Returns:
            The caller, its groups and their grants.

        Raises:
            HarborAuthError: The key is malformed, unknown, wrong, revoked, expired
                or for another environment; the message is the same in every case.
            HarborAuthorizationUnavailableError: The permission store could not be read,
                or too many keys not verified lately are waiting to read it.
        """
        started = time.perf_counter()
        access, cache = await self._resolve_key(raw_key)
        if self._telemetry is not None:
            report_context_lookup(
                self._telemetry, cache=cache, seconds=time.perf_counter() - started
            )
        return access

    def context_lifetime(self, raw_key: str) -> timedelta:
        """Return how much longer ``context_for_key`` answers the key from the cache.

        A caller that holds a request open checks its key again after this long. A revocation
        then goes unseen for at most ``cache_ttl``, because the next check reads the store.

        Args:
            raw_key: The key exactly as the caller presented it.

        Returns:
            The cached context's remaining lifetime, zero when nothing is cached.
        """
        return self._contexts.remaining(hash_key(raw_key))

    async def _resolve_key(self, raw_key: str) -> tuple[CallerAccess, ContextCache]:
        """Return the key's caller access, and whether the cache served it."""
        parsed = parse_key(raw_key)
        if parsed is None or parsed.environment != self._options.environment:
            raise _invalid_key()
        cache_key = hash_key(raw_key)
        cached = self._contexts.get(cache_key)
        if cached is not None:
            if cached.key_expires_at <= self._clock():
                raise _invalid_key()
            return cached, ContextCache.HIT
        if self._was_rejected(parsed.key_id, raw_key):
            raise _invalid_key()
        forget_count_at_load = self._forget_count
        loaded = await self._load_key(ApiKeyId(parsed.key_id), cache_key)
        if loaded is None:
            self._unknown_key_ids.put(parsed.key_id, parsed.key_id, lifetime=REJECTED_KEY_TTL)
            raise _invalid_key()
        now = self._clock()
        if not self._is_usable(loaded, raw_key, now):
            self._rejected_keys.put(parsed.key_id, loaded, lifetime=REJECTED_KEY_TTL)
            raise _invalid_key()
        self._verified_keys.put(cache_key, loaded.key_id, lifetime=VERIFIED_KEY_TTL)
        access = CallerAccess(
            caller=loaded.caller,
            key_id=loaded.key_id,
            group_ids=loaded.group_ids,
            grants=loaded.grants,
            key_expires_at=loaded.expires_at,
            legacy_owner=loaded.legacy_owner,
        )
        if self._forget_count == forget_count_at_load:
            lifetime = min(self._options.cache_ttl, loaded.expires_at - now)
            self._contexts.put(cache_key, access, lifetime=lifetime)
        return access, ContextCache.MISS

    async def check_request(self, access: CallerAccess, request: AccessRequest) -> AccessContext:
        """Decide whether the caller may make the request and what data it reaches.

        The first failure decides: anything outside the grants is not found, a role
        that is too low is forbidden, and an unreadable store is unavailable. A reader
        action that names nothing is allowed and gets the caller's whole scope, which
        may be empty. A named tenant that is no valid tenant ID is refused before any
        store read. The open access decision scope learns the caller first, and the tenant
        and project only once the request is allowed.

        Args:
            access: The caller, fresh from ``context_for_key`` for this request. Do not hold
                it across a long session, since its grants are only as new as the cache.
            request: The action, tenant and named projects and sources.

        Returns:
            The caller, the tenant and the scope every later search must filter on.

        Raises:
            HarborValidationError: The request names a malformed tenant ID;
                ``details["field"]`` is ``tenant_id``.
            TenantRequiredError: The caller reaches every tenant and the request names none.
            HarborNotFoundError: The tenant or a named item lies outside the grants, or a
                tenant named by a caller who reaches every tenant does not exist.
            HarborAuthError: The role is too low for the action (``forbidden`` is set).
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        note_caller(access)
        if request.tenant_id is not None:
            _check_named_tenant(request.tenant_id)
        try:
            return await self._decide(access, request)
        except asyncio.CancelledError:
            note_check_cancelled()
            raise
        except Exception as error:
            note_check_refusal(error)
            raise

    async def _decide(self, access: CallerAccess, request: AccessRequest) -> AccessContext:
        """Build the context ``check_request`` allows, or raise its refusal."""
        tenant = _chosen_tenant(access, request)
        scope = scope_for(access.grants, tenant)
        narrowing = request.narrowing
        located = LocatedResources(projects={}, sources={})
        if _is_foreign_tenant(access, tenant) or narrowing.project_ids or narrowing.source_ids:
            located = await self._reader.locate(
                tenant,
                Narrowing(
                    project_ids=narrowing.project_ids,
                    source_ids=narrowing.source_ids | scope.source_ids,
                ),
            )
        if _is_foreign_tenant(access, tenant) and not located.tenant_exists:
            raise HarborNotFoundError(NOT_FOUND_MESSAGE)
        narrowed = narrow(scope, narrowing, located)
        _require_role(access, request, tenant, located)
        context = AccessContext(
            principal_id=access.caller.principal_id, tenant_id=tenant, scope=narrowed
        )
        note_context(context, narrowing)
        return context

    async def final_check[T](
        self,
        scope: AccessScope,
        candidates: Sequence[T],
        *,
        ref: Callable[[T], CandidateRef | None],
    ) -> FinalCheck[T]:
        """Keep only candidates whose document is in scope and whose version is ACTIVE.

        Reads the documents' current labels and ACTIVE versions from the permission
        store in one lookup, and makes none when no candidate has a reference. A candidate
        is dropped when it has no reference, its document is unknown, it lies outside the
        scope, or its version is not the ACTIVE one; the first reason found is counted.

        Args:
            scope: The scope ``check_request`` built for this request, from a ``CallerAccess``
                taken fresh from ``context_for_key`` for it.
            candidates: Search results to check.
            ref: Gives the document and version a candidate came from, or ``None`` when
                it carries no usable reference.

        Returns:
            The kept candidates in input order, and the drop count per reason that occurred.

        Raises:
            HarborAuthorizationUnavailableError: The permission store could not be read;
                no candidate is returned.
        """
        refs = [ref(candidate) for candidate in candidates]
        document_ids = list(dict.fromkeys(r.document_id for r in refs if r is not None))
        facts: Mapping[DocumentId, DocumentFacts] = {}
        if document_ids:
            facts = await self._reader.document_facts(document_ids)
        kept: list[T] = []
        dropped: Counter[DropReason] = Counter()
        for candidate, candidate_ref in zip(candidates, refs, strict=True):
            reason = _drop_reason(scope, candidate_ref, facts)
            if reason is None:
                kept.append(candidate)
            else:
                dropped[reason] += 1
        return FinalCheck(kept=tuple(kept), dropped=MappingProxyType(dict(dropped)))

    async def readable_documents(
        self, scope: AccessScope, document_ids: Collection[DocumentId]
    ) -> frozenset[DocumentId]:
        """Return which of the documents ``scope`` may read now.

        It decides on text made from the documents earlier, such as a stored answer, so any
        ACTIVE version will do. A document that is unknown, outside the scope or without an
        ACTIVE version is left out. Makes one lookup, and none when no document is named.

        Args:
            scope: Everything the caller may read, from a ``CallerAccess`` taken fresh from
                ``context_for_key`` for this request.
            document_ids: Documents to look up.

        Returns:
            The readable ones among ``document_ids``.

        Raises:
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        facts = await self._reader.document_facts(document_ids)
        return frozenset(
            document_id
            for document_id, document in facts.items()
            if document.active_version_id is not None and in_scope(scope, document.labels)
        )

    async def documents_in_scope(
        self, scope: AccessScope, document_ids: Collection[DocumentId]
    ) -> frozenset[DocumentId]:
        """Return which of the documents lie inside ``scope``, published or retired.

        Only for deciding whether a document's ID and source link may be shown, such as an
        attachment's parent that was retired before it. Releasing content takes
        ``final_check`` or ``readable_documents``, which also need an ACTIVE version. Makes
        one lookup, and none when no document is named.

        Args:
            scope: Everything the caller may read, from a ``CallerAccess`` taken fresh from
                ``context_for_key`` for this request.
            document_ids: Documents to look up.

        Returns:
            The ones among ``document_ids`` the store knows inside ``scope``.

        Raises:
            HarborAuthorizationUnavailableError: The permission store could not be read.
        """
        facts = await self._reader.document_facts(document_ids)
        return frozenset(
            document_id
            for document_id, document in facts.items()
            if in_scope(scope, document.labels)
        )

    def forget_key(self, key_id: ApiKeyId) -> None:
        """Drop every cached context of a key, for example after it is revoked here.

        Only this process's cache is cleared; another process keeps a context it cached
        before the change for at most ``cache_ttl``. A load already in flight here is
        answered but not cached, so it cannot bring the old context back.

        Args:
            key_id: Key whose cached contexts to drop.
        """
        self._forget_count += 1
        self._contexts.discard_where(lambda access: access.key_id == key_id)

    def _was_rejected(self, key_id: str, raw_key: str) -> bool:
        """Tell whether the key is still known to be bad, without reading the store.

        A stored key that was refused is compared again, so a guess at its secret never
        shuts out the holder of the right one.
        """
        if self._unknown_key_ids.get(key_id) is not None:
            return True
        rejected = self._rejected_keys.get(key_id)
        return rejected is not None and not self._is_usable(rejected, raw_key, self._clock())

    async def _load_key(self, key_id: ApiKeyId, cache_key: str) -> LoadedKey | None:
        """Read the key from the store, in a shared place unless it was verified lately.

        Anyone can send invented keys, and each one costs a read. Only callers without a
        recently verified key compete with them.
        """
        if self._verified_keys.get(cache_key) is not None:
            return await self._reader.load_key(key_id)
        async with self._unverified_read():
            return await self._reader.load_key(key_id)

    @asynccontextmanager
    async def _unverified_read(self) -> AsyncIterator[None]:
        """Hold one of the ``UNVERIFIED_KEY_READS`` places, or fail as unavailable."""
        try:
            async with asyncio.timeout(UNVERIFIED_KEY_WAIT.total_seconds()):
                await self._unverified_reads.acquire()
        except TimeoutError as exc:
            raise KeyChecksBusyError("too many key checks are waiting") from exc
        try:
            yield
        finally:
            self._unverified_reads.release()

    def _is_usable(self, loaded: LoadedKey, raw_key: str, now: datetime) -> bool:
        """Tell whether the stored key matches, is unrevoked, unexpired and in this environment."""
        return (
            hash_matches(raw_key, loaded.secret_hash)
            and loaded.revoked_at is None
            and loaded.expires_at > now
            and loaded.environment == self._options.environment
        )


def _invalid_key() -> HarborAuthError:
    """Build the one error every rejected key gets."""
    return HarborAuthError(INVALID_KEY_MESSAGE)


def _drop_reason(
    scope: AccessScope,
    candidate_ref: CandidateRef | None,
    facts: Mapping[DocumentId, DocumentFacts],
) -> DropReason | None:
    """Return why a candidate must be dropped, or ``None`` when it may be kept."""
    if candidate_ref is None:
        return DropReason.MALFORMED
    document = facts.get(candidate_ref.document_id)
    if document is None:
        return DropReason.UNKNOWN_DOCUMENT
    if not in_scope(scope, document.labels):
        return DropReason.OUT_OF_SCOPE
    if document.active_version_id != candidate_ref.document_version_id:
        return DropReason.NOT_ACTIVE
    return None


def _check_named_tenant(tenant_id: TenantId) -> None:
    """Refuse a malformed tenant ID, noted as an invalid request for every transport."""
    try:
        check_tenant_id(tenant_id)
    except HarborValidationError:
        note_invalid_request()
        raise


def _chosen_tenant(access: CallerAccess, request: AccessRequest) -> TenantId:
    """Pick the request's tenant, or fail when it is not named or not reachable."""
    reaches_all = any(grant.target.all_tenants for grant in access.grants)
    if request.tenant_id is None:
        if reaches_all:
            raise TenantRequiredError("tenant_id is required")
        return access.caller.tenant_id
    if request.tenant_id != access.caller.tenant_id and not reaches_all:
        raise HarborNotFoundError(NOT_FOUND_MESSAGE)
    return request.tenant_id


def _is_foreign_tenant(access: CallerAccess, tenant: TenantId) -> bool:
    """Tell whether the request reaches a tenant other than the caller's own."""
    return tenant != access.caller.tenant_id


def _action_targets(
    request: AccessRequest, tenant: TenantId, located: LocatedResources
) -> list[ResourceRef]:
    """List what the action applies to: each named item, or the tenant when none is named.

    ``narrow`` must have run first: every named source is looked up in ``located.sources``,
    which holds only items that exist.
    """
    narrowing = request.narrowing
    if not narrowing.project_ids and not narrowing.source_ids:
        return [ResourceRef(tenant)]
    projects = [ResourceRef(tenant, project_id) for project_id in narrowing.project_ids]
    sources = [located.sources[source_id] for source_id in narrowing.source_ids]
    return [*projects, *sources]


def _require_role(
    access: CallerAccess, request: AccessRequest, tenant: TenantId, located: LocatedResources
) -> None:
    """Fail unless the grants let the caller perform a non-reader action on every target."""
    if required_role(request.action) is GrantRole.READER:
        return
    outcomes = {
        action_outcome(access.grants, request.action, target)
        for target in _action_targets(request, tenant, located)
    }
    if ActionOutcome.NOT_FOUND in outcomes:
        raise HarborNotFoundError(NOT_FOUND_MESSAGE)
    if ActionOutcome.FORBIDDEN in outcomes:
        raise HarborAuthError(FORBIDDEN_MESSAGE, forbidden=True)
