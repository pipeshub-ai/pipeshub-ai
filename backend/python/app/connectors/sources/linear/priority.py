"""A Linear issue's priority as the record stores it.

Linear's ``Issue.priority`` is a number: 0 = No priority, 1 = Urgent, 2 = High, 3 = Medium, 4 = Low. "No priority" is a
fact about the issue, stored as no value, as every other source stores an issue without a priority; so the record query
counts it under ``priority missing: true``. ``Priority.UNKNOWN`` is kept for a number Linear did not document.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from app.models.entities import Priority, Record, TicketRecord

if TYPE_CHECKING:
    from collections.abc import Mapping

NO_PRIORITY = 0
_PRIORITIES: dict[int, Priority] = {1: Priority.HIGHEST, 2: Priority.HIGH, 3: Priority.MEDIUM, 4: Priority.LOW}


def issue_priority(issue: Mapping[str, Any], stored: Record | None) -> Priority | str | None:
    """The priority to store for ``issue``; the stored ticket's when the payload did not read it."""
    if issue.get("priority") is None:
        # Not read (a stub built without describe, a narrower query): the stored value stays, never "no priority".
        return stored.priority if isinstance(stored, TicketRecord) else None
    value = issue["priority"]
    # A bool is an int in Python; the field is a Float, so neither a bool nor a string is a value Linear sends.
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return Priority.UNKNOWN
    if value == NO_PRIORITY:
        return None
    if value != int(value):
        return Priority.UNKNOWN
    return _PRIORITIES.get(int(value), Priority.UNKNOWN)
