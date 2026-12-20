"""Access control use cases: keys, contexts, the final check, admin and decisions.

Depends on core only. It never imports adapters or vendor SDKs.
"""

from .access_admin_service import (
    ADMIN_API_REVOCATION_REASON,
    DEFAULT_ADMIN_GROUP,
    AccessAdminOptions,
    AccessAdminService,
    BootstrapRequest,
    BootstrapResult,
)
from .access_service import (
    AccessRequest,
    AccessService,
    AccessServiceOptions,
    DropReason,
    FinalCheck,
)
from .api_key_service import (
    KEY_NAME_RE,
    MAX_LIFETIME,
    MIN_LIFETIME,
    ApiKeyManagementService,
    ApiKeyPolicyError,
    ApiKeyVerificationService,
    KeyNotFound,
    VerifiedKey,
)
from .decision import (
    NO_OPERATION,
    AccessDecision,
    AccessTelemetry,
    ContextCache,
    DecisionRecord,
    Transport,
    access_decision,
    current_operation,
    name_operation,
    note_caller,
    note_check_refusal,
    note_context,
    note_final_check,
    note_invalid_request,
    note_refusal,
)

__all__ = [
    "ADMIN_API_REVOCATION_REASON",
    "DEFAULT_ADMIN_GROUP",
    "KEY_NAME_RE",
    "NO_OPERATION",
    "AccessAdminOptions",
    "AccessAdminService",
    "BootstrapRequest",
    "BootstrapResult",
    "AccessDecision",
    "AccessRequest",
    "AccessService",
    "AccessServiceOptions",
    "AccessTelemetry",
    "MAX_LIFETIME",
    "MIN_LIFETIME",
    "ApiKeyManagementService",
    "ApiKeyPolicyError",
    "ApiKeyVerificationService",
    "ContextCache",
    "DecisionRecord",
    "DropReason",
    "FinalCheck",
    "KeyNotFound",
    "Transport",
    "VerifiedKey",
    "access_decision",
    "current_operation",
    "name_operation",
    "note_caller",
    "note_check_refusal",
    "note_context",
    "note_final_check",
    "note_invalid_request",
    "note_refusal",
]
