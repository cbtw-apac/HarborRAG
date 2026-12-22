"""Access context, grants and security policies shared by every HarborRAG package.

Core imports nothing HarborRAG-specific beyond its own modules.
"""

from .context import (
    ALL_TENANTS,
    AccessContext,
    AccessScope,
    CorpusMode,
    ScopeCoverage,
    corpus_mode_for_tenant,
)
from .field_names import canonical_field_name, canonical_field_tokens
from .grants import (
    ROLE_RANK,
    Caller,
    CallerAccess,
    CallerKind,
    Grant,
    GrantRole,
    ResourceRef,
    covers,
    reaches,
)
from .redaction import redact_mapping, redact_secrets
from .remote_transport import RemoteTransportPolicy, is_loopback_host
from .url_policy import URLPolicy, URLPolicyError

__all__ = [
    "ALL_TENANTS",
    "ROLE_RANK",
    "AccessContext",
    "AccessScope",
    "Caller",
    "CallerAccess",
    "CallerKind",
    "CorpusMode",
    "Grant",
    "GrantRole",
    "RemoteTransportPolicy",
    "ResourceRef",
    "ScopeCoverage",
    "URLPolicy",
    "URLPolicyError",
    "canonical_field_name",
    "canonical_field_tokens",
    "corpus_mode_for_tenant",
    "covers",
    "is_loopback_host",
    "reaches",
    "redact_mapping",
    "redact_secrets",
]
