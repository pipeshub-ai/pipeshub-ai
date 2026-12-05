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


def error_text_matches(error: BaseException, pattern: re.Pattern[str]) -> bool:
    """Whether ``pattern`` (a store's error code, such as Arango's ``[1200]``) is in ``error``'s text or, for one of the
    errors above, in its cause's: the text its message quoted before it became fixed. Answers yes or no, so the text
    never leaves here."""
    if pattern.search(str(error)):
        return True
    cause = error.__cause__ if isinstance(error, _FIXED_MESSAGE_ERRORS) else None
    return cause is not None and pattern.search(str(cause)) is not None
