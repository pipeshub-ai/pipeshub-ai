"""The fixed lines a record query answer states about the hierarchy, a breakdown,
archived records left out and a count that did not finish, and the caps behind them. One place, so every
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

# --- people ---------------------------------------------------------------------------------------------------------

# A page's labels move no version, so an answer that read them says from when: the oldest read it took a list from.
PAGE_LABELS_READ_SINCE = "page labels as read on or after {day}"
# And how many pages it could not take a list from, with the same words each time: their labels are not known.
PAGE_LABELS_NOT_KNOWN = "{count} pages: label list older than 30 days or never read"

# Said, with the same words, whenever a person condition that commenters can answer meets a source whose commenters
# are not all read yet: it names no record and no person, so it tells nothing about what the asker cannot open.
COMMENTERS_NOT_ALL_READ = "at least: not every commenter of a source in scope is linked to its records"
# A source of records the asker may be able to open was not read (``EntityAccessContext.by_record_app_ids``, ``left_out``). It
# names none: which one it is may be news to them.
SOURCES_LEFT_OUT = "at least: not every source you can open records of could be read for this"
# The same beside a line that says the total is no lower bound (``NO_LOWER_BOUND``).
SOURCES_LEFT_OUT_NO_BOUND = "not exact: not every source you can open records of could be read for this"
# Said, with the same words, whenever a question about authors meets a chat source whose records may not all name their
# authors (``chat_authors``): older records not backfilled, or one the asker can open marked ``authorsPartial``. It names no
# record and no person, so it tells nothing about what the asker cannot open.
CHAT_AUTHORS_NOT_ALL_READ = "at least: some chat records of a source in scope may not name every author"
APP_MESSAGES_NOT_INDEXED = "messages posted only by apps are not indexed for this source"
# Qualifiers that say what the source holds, not how far the count got: a count that stopped early still says them.
SHOWN_WHEN_STOPPED: frozenset[str] = frozenset({APP_MESSAGES_NOT_INDEXED, SOURCES_LEFT_OUT, SOURCES_LEFT_OUT_NO_BOUND})
# The same, when a condition that an unlinked author makes true (nobody wrote it, not written by someone) is asked: the copy of
# such an author can take a record out, so the total is no lower bound either.
CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND = "not exact: some chat records of a source in scope may not name every author"
# Qualifiers that say a total may count records that do not match: a count that also stopped early is then no lower
# bound either, so it is never shown as "at least".
NO_LOWER_BOUND: frozenset[str] = frozenset({CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND})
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
NOT_A_CARRIER_MSG = ("attached_to reads the files a ticket, page, mail, message, deal, case, task or project carries; "
                     "a {record_type} carries none: use inside for what it holds.")
# A zero over a person id that names no member. The same line whether the id names a person only records name or
# nothing at all, so the answer never says which ids exist; an id from an earlier turn can go stale when the person
# becomes a member or is merged. It speaks of this query only: records naming the person may fail its other conditions.
PERSON_NOT_MEMBER_ZERO = ("Person {person_id} is not a member's id, and this query matched nothing: if the id came "
                          "from an earlier answer, find the person again with search_entities.")

# --- states of work ---------------------------------------------------------------------------------------------------

# People say "open" for all that is not done; the state ``open`` holds only what its source calls neither started nor not
# started. Said when a question names some of those states and reads as asking for all; counts of records the asker can open.
OPEN_LEFT_OUT = 'Left out: {counts} (not done either: for everyday "open" ask for not_started, in_progress and open together).'

# --- types of tickets -------------------------------------------------------------------------------------------------

# People call every ticket of a tracker an issue; the stored type ISSUE holds only those their source gave no other type.
# Said when a question names that type and reads as asking for all; counts of records the asker can open.
ISSUES_LEFT_OUT = ('Left out: {n} more tickets of other types ({counts}). The type ISSUE holds only tickets whose source gives '
                   'them no other type: for everyday "issues" ask for record_type TICKET without item_type.')

# --- links ------------------------------------------------------------------------------------------------------------

# The row read and the scan match a link of a relation in either direction, so the number counts both sides: the
# line says so until direction is read (a relation is then a verb with an inverse).
EITHER_DIRECTION = ("Counted in either direction: records with a {relation} link to or from these records.")

# --- ids ----------------------------------------------------------------------------------------------------------------

# A condition that takes ids got something no id looks like. Told from the form of the value alone, so a name that exists
# and one that does not get the same answer; run as it stands, it would match nothing and that zero would be called exact.
CONTAINER_TAKES_IDS = ("container takes ids, not names: find the project, team, space, channel or folder with search_entities "
                       "and pass its entityId.")
RECORDS_TAKE_IDS = ("{condition} takes record ids, not names, keys or links: find the record with lookup_record (a key or link) "
                    "or search_entities (a title) and pass its id.")
# An id of a container the asker can open, or that this turn showed them, where a record's id is needed. Both ways are named: told
# of ``container`` alone, a model gave a team the tickets of its sub-teams as its own.
CONTAINER_NOT_A_RECORD = ('{id} is a container (a project, team, space, channel or folder), not a record: instead of {condition} use '
                          '{{"entity": {{"type": "record_group", "id": "{id}"}}}} for what lies directly in it, or '
                          '{{"field": "container", "in": ["{id}"]}} to count what lies in containers nested in it (sub-teams) as well.')
# The same of a source of the asker's, which is no record group: only ``container`` counts it.
SOURCE_NOT_A_RECORD = ('{id} is a whole source, not a record: use {{"field": "container", "in": ["{id}"]}} instead of {condition}.')
# Counted as one condition, the records of the source would be missing from a number called exact.
SOURCES_AMONG_CONTAINERS = ("container takes whole sources (a knowledge base, an app) or containers inside one, not both together: "
                            "ask once for each.")

# --- people in a role -----------------------------------------------------------------------------------------------

# Withholds "exact" while a source in scope is still being read for the roles it writes (``role_carriers``) and a record the
# asker can open waits for the answer.
ROLES_STILL_CHECKED = "not complete yet: which roles a source records is still being checked, ask again in a moment"
# A grouping or summary by a people or record attribute whose matches hold more values than are read into who they name.
PEOPLE_COUNTED_APART = ("not exact: the matches hold too many different values to read who each names, so one person's "
                        "accounts may be counted apart; narrow the question")
# The same for a zero beside records whose source has no such role: none matched, but none of those was judged either.
ROLES_NOT_JUDGED = "not exact: the records named below were not judged"
ROLE_NOT_CHECKED = ("Not checked yet: {n} records. Which roles their source records is still being read, so whether anyone is "
                    "their {role} is not known. Say that {n} records are not checked yet, and to ask again in a minute.")
COMMENTERS_NOT_READ = ("Not counted: {n} records whose commenters were not read: whether anyone commented there is unknown, "
                       "neither a match nor a miss.")
ROLE_NOT_WRITTEN = ("Not counted: {n} records whose source records no {role} for their record type or for that record: whether "
                    "anyone holds it is unknown, neither a match nor a miss.")

# --- breakdowns -----------------------------------------------------------------------------------------------------

OTHER_GROUP = "(other)"
TOP_GROUPS_CAPPED = "top groups among the records counted"

# --- archived content -----------------------------------------------------------------------------------------------

# A query that names neither content_state nor a record by id leaves archived records out, as their source does. The
# count is over records the asker can open; a count that did not finish states no number. The form the line names keeps
# records with no stored state: a content_state condition would leave out every one, of every other source too.
ARCHIVED_INCLUDE = 'add describe: ["content_state"] to include them'
ARCHIVED_NOT_COUNTED = "{n} archived {noun} {verb} not counted; " + ARCHIVED_INCLUDE + "."
ARCHIVED_NOT_COUNTED_UNSURE = "Archived {noun} are not counted; " + ARCHIVED_INCLUDE + "."
# Text alone ranks and counts nothing, and describe needs a condition: the line names both.
ARCHIVED_NOT_LISTED = (
    "Archived {noun} are not listed; name a condition (such as source) and " + ARCHIVED_INCLUDE + "."
)
# (one, several) by record type; records of several types, or of any other type, are "records".
ARCHIVED_NOUNS: dict[str, tuple[str, str]] = {
    "CONFLUENCE_PAGE": ("page", "pages"),
    "WEBPAGE": ("page", "pages"),
    "CONFLUENCE_BLOGPOST": ("blog post", "blog posts"),
}
_RECORDS = ("record", "records")


def _archived_nouns(record_types: list[str]) -> tuple[str, str]:
    nouns = {ARCHIVED_NOUNS.get(t, _RECORDS) for t in record_types}
    return nouns.pop() if len(nouns) == 1 else _RECORDS


def archived_not_listed(record_types: list[str]) -> str:
    """The line for archived records left out of a ranking that counts nothing."""
    return ARCHIVED_NOT_LISTED.format(noun=_archived_nouns(record_types)[1])


def archived_not_counted(record_types: list[str], n: int | None) -> str:
    """The line for archived records left out: of ``record_types``, ``n`` of them, or no number when ``n`` is None."""
    one, many = _archived_nouns(record_types)
    if n is None:
        return ARCHIVED_NOT_COUNTED_UNSURE.format(noun=many)
    return ARCHIVED_NOT_COUNTED.format(n=n, noun=one if n == 1 else many, verb="is" if n == 1 else "are")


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
    "ARCHIVED_INCLUDE",
    "ARCHIVED_NOT_COUNTED",
    "ARCHIVED_NOT_COUNTED_UNSURE",
    "ARCHIVED_NOT_LISTED",
    "ARCHIVED_NOUNS",
    "CONTAINER_NOT_A_RECORD",
    "CONTAINER_TAKES_IDS",
    "DEPTH_SENTENCE",
    "HIERARCHY_GUIDE",
    "INSIDE_NOT_OFFERED_MSG",
    "INSIDE_ZERO_GUARD",
    "ISSUES_LEFT_OUT",
    "LINKED_ZERO_GUARD",
    "MAX_GROUP_KEYS",
    "MAX_ZERO_GUARD_ROOTS",
    "MIXED_MEMBERSHIP_MSG",
    "PERSON_NOT_MEMBER_ZERO",
    "NOT_A_CARRIER_MSG",
    "NO_READABLE_PARENT",
    "OPEN_LEFT_OUT",
    "EITHER_DIRECTION",
    "OTHER_GROUP",
    "RECORDS_TAKE_IDS",
    "ROLES_NOT_JUDGED",
    "ROLES_STILL_CHECKED",
    "COMMENTERS_NOT_READ",
    "ROLE_NOT_CHECKED",
    "ROLE_NOT_WRITTEN",
    "SOURCES_AMONG_CONTAINERS",
    "SOURCES_LEFT_OUT",
    "SOURCES_LEFT_OUT_NO_BOUND",
    "SOURCE_NOT_A_RECORD",
    "STALE_MEMBERSHIP",
    "STOPPED_BEFORE_ANY_MSG",
    "TOP_GROUPS_CAPPED",
    "UNDECLARED_ROOT_MSG",
    "UNDECLARED_ZERO",
    "WORDS_ONLY_RANKING",
    "TextStep",
    "archived_not_counted",
    "archived_not_listed",
    "count_text",
]
