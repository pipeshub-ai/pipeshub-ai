"""The fixed lines a record query answer states about the hierarchy, a breakdown
and a count that did not finish, and the caps behind them. One place, so every
line is fixed text plus counts, ids and record types, never free text from a
record; ``number_class`` holds the labels of the numbers themselves.
"""

from __future__ import annotations

from enum import StrEnum

# Distinct group keys one query holds in memory; past it new keys go to the other group and the groups are labelled.
MAX_GROUP_KEYS = 10_000
# Records named in linked_to that the zero guard counts sub-items for; the rest get no pointer line.
MAX_ZERO_GUARD_ROOTS = 3

# --- hierarchy ------------------------------------------------------------------------------------------------------

# A walk deeper than one level counts only what it reached through records the asker can open. Said on every such
# answer, whether or not anything was pruned, so it tells nothing about hidden records.
DEPTH_SENTENCE = "counts sub-items reachable through records you can open"
UNDECLARED_ZERO = ("not a confirmed zero: no sub-items found, and this source has not declared how it records "
                   "what lies within a record")
STALE_MEMBERSHIP = ("not exact: this source changed how it records what lies within a record and has not finished "
                    "re-syncing, so the count may change once it has")
UNDECLARED_ROOT_MSG = ("{record_type} records: their source has not declared how it records what lies within one, so "
                       "inside and parent cannot count it; filter on a field of the items instead (for an iteration "
                       "or a release, the iteration or release field).")
MIXED_MEMBERSHIP_MSG = "These records hold their sub-items in different ways; ask about one of them at a time."
INSIDE_NOT_OFFERED_MSG = "parent in [...] needs the inside condition, which this workspace does not offer."
NO_READABLE_PARENT = "(no parent you can open)"
HIERARCHY_GUIDE = (
    'Hierarchy (epics, parents, sub-tasks, subtasks, children, sub-issues): {"inside": {"id": <record id>, "depth": '
    '1-8}} counts what lies within a record (depth 1: its direct children); {"field": "parent", "in": [<record id>]} '
    'is its direct children; {"field": "parent", "missing": true} finds records with no parent you can open; '
    'group_by {"field": "parent"} counts per parent.'
)
LINKED_ZERO_GUARD = ("Record {record_id} has no links you can open; it has {n} sub-items you can open: use inside to "
                     "count within it.")
INSIDE_ZERO_GUARD = ("Record {record_id} has no sub-items you can open; it links to {n} records you can open: use "
                     "linked_to to count those.")

# --- links ------------------------------------------------------------------------------------------------------------

# The row read and the scan match a link of a relation in either direction, so the number counts both sides: the
# line says so until direction is read (a relation is then a verb with an inverse).
EITHER_DIRECTION = ("Counted in either direction: records with a {relation} link to or from these records.")

# --- people in a role -----------------------------------------------------------------------------------------------

ROLE_NOT_WRITTEN = ("Not counted: {n} records whose source does not record a {role} for their record type, or has not "
                    "been checked for it yet: whether anyone holds it is unknown, neither a match nor a miss.")

# --- breakdowns -----------------------------------------------------------------------------------------------------

OTHER_GROUP = "(other)"
TOP_GROUPS_CAPPED = "top groups among the records counted"

# --- counts that did not finish -------------------------------------------------------------------------------------

# A count that stopped before it admitted any record says nothing about how many match: no number, no "exact".
STOPPED_BEFORE_ANY_MSG = (
    "No matching record found among the records you can open that were checked before the count stopped at its time "
    "or size limit; narrow the question to a project, space, team, person or date range to look further."
)


# --- the text step ---------------------------------------------------------------------------------------------------


class TextStep(StrEnum):
    """What a record query's text step did. ``WORDS_ONLY``: the search by meaning did not answer in time, so the same search ranked
    by its sparse (word) leg alone; such a ranking is never scored or shown as one by meaning."""

    RAN = "ran"
    WORDS_ONLY = "words_only"
    DID_NOT_RUN = "did_not_run"
    NARROW_TO_RANK = "narrow_to_rank"


# Said before a ``WORDS_ONLY`` ranking, ahead of the line that says what it ranks over.
WORDS_ONLY_RANKING = ("Ranked by the question's words only: the search by meaning did not answer in time, so this order "
                      "matches words, not meaning.")


def count_text(n: int, *, complete: bool) -> str:
    """A count as a line states it: exact, or a lower bound."""
    return str(n) if complete else f"at least {n}"


__all__ = [
    "DEPTH_SENTENCE",
    "HIERARCHY_GUIDE",
    "INSIDE_NOT_OFFERED_MSG",
    "INSIDE_ZERO_GUARD",
    "LINKED_ZERO_GUARD",
    "MAX_GROUP_KEYS",
    "MAX_ZERO_GUARD_ROOTS",
    "MIXED_MEMBERSHIP_MSG",
    "NO_READABLE_PARENT",
    "EITHER_DIRECTION",
    "OTHER_GROUP",
    "ROLE_NOT_WRITTEN",
    "STALE_MEMBERSHIP",
    "STOPPED_BEFORE_ANY_MSG",
    "TOP_GROUPS_CAPPED",
    "UNDECLARED_ROOT_MSG",
    "UNDECLARED_ZERO",
    "WORDS_ONLY_RANKING",
    "TextStep",
    "count_text",
]
