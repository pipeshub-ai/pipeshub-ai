"""The fixed lines a record query answer states about the hierarchy, a breakdown,
archived records left out and a count that did not finish, and the caps behind them. One place, so every
line is fixed text plus counts, ids and record types, never free text from a
record; ``number_class`` holds the labels of the numbers themselves.
"""

from __future__ import annotations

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

# --- archived content -----------------------------------------------------------------------------------------------

# A query that names neither content_state nor a record by id leaves archived records out, as their source does. The
# count is over records the asker can open; a count that did not finish states no number.
ARCHIVED_NOT_COUNTED = "{n} archived {noun} {verb} not counted; name content_state to include them."
ARCHIVED_NOT_COUNTED_UNSURE = "Archived {noun} are not counted; name content_state to include them."
# (one, several) by record type; records of several types, or of any other type, are "records".
ARCHIVED_NOUNS: dict[str, tuple[str, str]] = {
    "CONFLUENCE_PAGE": ("page", "pages"),
    "WEBPAGE": ("page", "pages"),
    "CONFLUENCE_BLOGPOST": ("blog post", "blog posts"),
}
_RECORDS = ("record", "records")


def archived_not_counted(record_types: list[str], n: int | None) -> str:
    """The line for archived records left out: of ``record_types``, ``n`` of them, or no number when ``n`` is None."""
    nouns = {ARCHIVED_NOUNS.get(t, _RECORDS) for t in record_types}
    one, many = nouns.pop() if len(nouns) == 1 else _RECORDS
    if n is None:
        return ARCHIVED_NOT_COUNTED_UNSURE.format(noun=many)
    return ARCHIVED_NOT_COUNTED.format(n=n, noun=one if n == 1 else many, verb="is" if n == 1 else "are")


# --- counts that did not finish -------------------------------------------------------------------------------------

# A count that stopped before it admitted any record says nothing about how many match: no number, no "exact".
STOPPED_BEFORE_ANY_MSG = (
    "No matching record found among the records you can open that were checked before the count stopped at its time "
    "or size limit; narrow the question to a project, space, team, person or date range to look further."
)


def count_text(n: int, *, complete: bool) -> str:
    """A count as a line states it: exact, or a lower bound."""
    return str(n) if complete else f"at least {n}"


__all__ = [
    "ARCHIVED_NOT_COUNTED",
    "ARCHIVED_NOT_COUNTED_UNSURE",
    "ARCHIVED_NOUNS",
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
    "archived_not_counted",
    "count_text",
]
