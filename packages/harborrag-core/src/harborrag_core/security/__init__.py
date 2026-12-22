"""Access context, grants and security policies shared by every HarborRAG package.

Core imports nothing HarborRAG-specific beyond its own modules.
"""

from .context import AccessContext, AccessScope, ScopeCoverage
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
    "ROLE_RANK",
    "AccessContext",
    "AccessScope",
    "Caller",
    "CallerAccess",
    "CallerKind",
    "Grant",
    "GrantRole",
    "RemoteTransportPolicy",
    "ResourceRef",
    "ScopeCoverage",
    "URLPolicy",
    "URLPolicyError",
    "canonical_field_name",
    "canonical_field_tokens",
    "covers",
    "is_loopback_host",
    "reaches",
    "redact_mapping",
    "redact_secrets",
]
