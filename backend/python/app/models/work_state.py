"""Status categories every source's statuses map to.

Raw status names differ per workspace ("Ready for QA", "Triage", "Won't do"),
so counts, roll-ups and filters across sources read a category instead. A
connector passes the source's own category when the source has one (Jira's
status category, Linear's state type, GitHub's close reason); otherwise the
normalised ``Status`` decides. A status no rule covers stays None, which a
result reports as not mapped rather than guessing.
"""

from __future__ import annotations

from enum import Enum


class StateCategory(str, Enum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    # Not closed, and the source does not say whether work has started
    # (a GitHub or GitLab issue that is simply open).
    OPEN = "open"
    DONE = "done"
    CANCELLED = "cancelled"


# Keyed by ``app.models.entities.Status`` values; that module stores the category,
# so importing it here would be circular.
_BY_STATUS: dict[str, StateCategory] = {
    "NEW": StateCategory.NOT_STARTED,
    "OPEN": StateCategory.OPEN,
    "REOPENED": StateCategory.OPEN,
    "IN_PROGRESS": StateCategory.IN_PROGRESS,
    "PENDING": StateCategory.IN_PROGRESS,
    "WAITING": StateCategory.IN_PROGRESS,
    "BLOCKED": StateCategory.IN_PROGRESS,
    "QA": StateCategory.IN_PROGRESS,
    "RESOLVED": StateCategory.DONE,
    "DONE": StateCategory.DONE,
    "CLOSED": StateCategory.DONE,
    "CANCELLED": StateCategory.CANCELLED,
}


def state_category_of(status: Enum | str | None, source_category: StateCategory | str | None = None) -> str | None:
    """The category value to store: the source's own when it gave one, else
    the one the normalised status implies, else None (not mapped)."""
    if source_category:
        return StateCategory(source_category).value
    if status is None:
        return None
    value = status.value if isinstance(status, Enum) else str(status).strip().upper()
    found = _BY_STATUS.get(value)
    return found.value if found else None


__all__ = ["StateCategory", "state_category_of"]
