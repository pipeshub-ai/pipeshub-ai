"""Backend-neutral graph errors, so callers need not import driver exceptions."""

import re

from app.exceptions.graph_db_exceptions import (
    GraphLockUnavailableError,
    GraphQueryError,
)


class UniqueConstraintViolation(Exception):
    """A write hit a unique constraint (Neo4j) or unique index (Arango).

    Raise it ``from`` the driver's error with a fixed message, never ``str(e)``: a
    Neo4j constraint error names the clashing value, and every line that formats
    this error prints its message.
    """


def violates_unique_constraint(message: str) -> bool:
    lowered = message.lower()
    return (
        "unique constraint violated" in lowered
        or "[1210]" in lowered
        or re.search(r'errornum"?\s*:\s*1210', lowered) is not None
        # Two concurrent Arango transactions inserting the same unique key: the loser gets a
        # 1200 (write-write conflict, or a lock timeout when it waited) instead of 1210 until
        # the winner commits.
        or ("[1200]" in lowered and "in index" in lowered)
        or "already exists with label" in lowered
        or "constraintvalidationfailed" in lowered
    )


# Ours, raised ``from`` a driver's error with a fixed message: the driver's text, and the code in it, is in the cause.
_FIXED_MESSAGE_ERRORS = (UniqueConstraintViolation, GraphQueryError, GraphLockUnavailableError)


class UndeclaredEdgeCollectionsError(RuntimeError):
    """A delete met edge collections of the graph that its transaction had not declared. The store remembers them, so the
    same work in a new transaction declares them: its owner runs it once more."""


def error_text_matches(error: BaseException, pattern: re.Pattern[str]) -> bool:
    """Whether ``pattern`` (a store's error code, such as Arango's ``[1200]``) is in ``error``'s text or, for one of the
    errors above, in its cause's: the text its message quoted before it became fixed. Answers yes or no, so the text
    never leaves here."""
    if pattern.search(str(error)):
        return True
    cause = error.__cause__ if isinstance(error, _FIXED_MESSAGE_ERRORS) else None
    return cause is not None and pattern.search(str(cause)) is not None


# A write that lost to a concurrent write of the same row: ArangoDB's errorNum 1200, a Neo4j deadlock, a PostgreSQL
# serialization failure or deadlock (SQLSTATE 40001, 40P01). Sending the same idempotent write again is the remedy.
_WRITE_CONFLICT_TEXT = re.compile(r'write-write conflict|"errorNum"\s*:\s*1200\b|\[1200\]|DeadlockDetected', re.IGNORECASE)
_WRITE_CONFLICT_SQLSTATES = frozenset({"40001", "40P01"})


def is_write_conflict(error: BaseException) -> bool:
    """Whether ``error`` is a write-write conflict on any graph store; answers yes or no, so the text never leaves here."""
    for link in (error, error.__cause__):
        if link is not None and getattr(link, "sqlstate", None) in _WRITE_CONFLICT_SQLSTATES:
            return True
    return error_text_matches(error, _WRITE_CONFLICT_TEXT)
