"""Database runtime (asyncpg) behind a transaction pooler. See README.md."""

from app.core.db.config import DbConfig
from app.core.db.errors import (
    CachedPlanInvalidated,
    CapabilityError,
    CommitOutcomeUnknown,
    ConnectionLost,
    DbConfigError,
    DbError,
    DbTimeout,
    DeadlockDetected,
    FailedTransaction,
    LockTimeout,
    PoolTimeout,
    ProfileEpochMismatch,
    PrologueFailed,
    RetryableConflict,
    SerializationConflict,
    SessionRoleLeak,
    TooManyConnections,
    UnsupportedIsolation,
    UowUsageError,
    WritesRefused,
)
from app.core.db.uow import (
    KernelDB,
    OrgLimits,
    Tx,
    allowed_write,
    notify,
    refuse_writes,
    safe_request_id,
    writes_refused,
)

__all__ = [
    "CachedPlanInvalidated", "CapabilityError", "CommitOutcomeUnknown", "ConnectionLost", "DbConfig", "DbConfigError", "DbError", "DbTimeout",
    "DeadlockDetected", "FailedTransaction", "UowUsageError", "KernelDB", "LockTimeout", "OrgLimits", "PoolTimeout", "PrologueFailed", "ProfileEpochMismatch",
    "RetryableConflict", "SerializationConflict", "SessionRoleLeak", "TooManyConnections", "Tx", "UnsupportedIsolation", "WritesRefused", "allowed_write", "notify", "refuse_writes",
    "safe_request_id", "writes_refused",
]
