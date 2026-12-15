"""Access control use cases: keys, contexts, checks, admin, decisions, canaries.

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
    VerifiedKey,
)
from .canary_reset import (
    CANARY_ADMIN_KEY_NAME,
    CanaryResetResult,
    CanaryResetTools,
    CanarySnapshot,
    check_reset_allowed,
    reset_canary_corpus,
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
    note_context,
    note_final_check,
    note_refusal,
)

__all__ = [
    "ADMIN_API_REVOCATION_REASON",
    "CANARY_ADMIN_KEY_NAME",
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
    "CanaryResetResult",
    "CanaryResetTools",
    "CanarySnapshot",
    "MAX_LIFETIME",
    "MIN_LIFETIME",
    "ApiKeyManagementService",
    "ApiKeyPolicyError",
    "ApiKeyVerificationService",
    "ContextCache",
    "DecisionRecord",
    "DropReason",
    "FinalCheck",
    "Transport",
    "VerifiedKey",
    "access_decision",
    "check_reset_allowed",
    "current_operation",
    "name_operation",
    "note_caller",
    "note_context",
    "note_final_check",
    "note_refusal",
    "reset_canary_corpus",
]
