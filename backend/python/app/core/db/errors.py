"""Typed database errors. Anything else asyncpg raises (constraint violations, syntax errors) passes through unchanged."""

from __future__ import annotations


class DbError(Exception):
    """Base for errors the runtime classifies. ``log_error_class`` is the class log lines give it (app.utils.error_class)."""

    retry_after_s: float | None = None  # API layers answer 503 + Retry-After when set


class DbConfigError(DbError):
    """Missing or invalid database configuration (including a jobs unit of work without a jobs DSN)."""

    log_error_class = "misconfigured"


class RetryableConflict(DbError):
    """SQLSTATE 40001 / 40P01. ``KernelDB.run`` re-runs the whole callable; a bare ``uow()`` cannot."""

    log_error_class = "conflict"


class SerializationConflict(RetryableConflict):
    pass


class DeadlockDetected(RetryableConflict):
    pass


class CachedPlanInvalidated(RetryableConflict):
    """0A000 "cached plan must not change result type": a schema change outdated a cached prepared statement. asyncpg has
    already dropped the pool's statement cache, so ``KernelDB.run`` re-runs the callable once and it prepares afresh."""


class DbTimeout(DbError):
    """A statement (57014) or lock wait (55P03) timed out. Not retried."""

    retry_after_s = 1.0
    log_error_class = "timeout"


class LockTimeout(DbTimeout):
    pass


class PoolTimeout(DbTimeout):
    """No pooled connection became free within the class timeout."""


class ConnectionLost(DbError):
    """The server connection went away or could not be opened. ``retry_safe`` is true only when re-running cannot repeat an
    effect and may succeed at once (never for a full server: :class:`TooManyConnections`)."""

    log_error_class = "unavailable"

    def __init__(self, message: str, *, retry_safe: bool) -> None:
        super().__init__(message)
        self.retry_safe = retry_safe


class TooManyConnections(ConnectionLost):
    """The server has no connection slot left (53300). Never retried, by ``KernelDB.run`` or a search: every attempt forks a backend
    on a server that is already full."""

    def __init__(self) -> None:
        super().__init__("cannot connect", retry_safe=False)


class CommitOutcomeUnknown(DbError):
    """The connection was lost after COMMIT was sent. The transaction may or may not have committed."""

    log_error_class = "unavailable"


class SessionRoleLeak(DbError):
    """A session-level SET ROLE was found on a pooled connection; the connection was discarded."""


class ProfileEpochMismatch(DbError):
    """This process's deployment-profile epoch differs from the database's (a profile switch is under way)."""

    log_error_class = "misconfigured"


class PrologueFailed(DbError):
    """The unit-of-work prologue failed; no caller statement ran."""

    log_error_class = "misconfigured"


class CapabilityError(DbError):
    """The database lacks something the profile requires (strict mode)."""


class UnsupportedIsolation(DbError):
    """A write unit of work asked for an isolation level other than read_committed (the fence requires it)."""


class FailedTransaction(DbError):
    """A statement failed inside the unit and the error was swallowed: COMMIT would silently roll back, so the unit fails."""


class UowUsageError(DbError):
    """Misuse of the API: a unit started inside another unit, or a statement that changes the unit's identity."""


class WritesRefused(UowUsageError):
    """A write unit of work in a process that serves reads only (``refuse_writes``)."""
