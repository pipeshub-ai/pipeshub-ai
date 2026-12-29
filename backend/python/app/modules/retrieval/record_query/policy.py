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

# --- links ------------------------------------------------------------------------------------------------------------

# The row read and the scan match a link of a relation in either direction, so the number counts both sides: the
# line says so until direction is read (a relation is then a verb with an inverse).
EITHER_DIRECTION = ("Counted in either direction: records with a {relation} link to or from these records.")

# --- people in a role -----------------------------------------------------------------------------------------------

ROLE_NOT_WRITTEN = ("Not counted: {n} records whose source does not record the {role} role for their record type, or has not "
                    "been checked for it yet: whether anyone holds it is unknown, neither a match nor a miss.")

# A connector's records are read once for the roles they carry; until then nobody in a role is no fact there.
ROLES_NOT_READ_YET = ("not exact yet: who holds the asked role is still being read for some of these records, ask again in a "
                      "moment")

# --- words no record holds --------------------------------------------------------------------------------------------

# A count over a word nobody uses is no fact about the records: said, never counted as 0. What is listed as known is
# from readable containers and admitted records only, so a word that only hidden records hold reads as one found nowhere.
NOTHING_COUNTED = "Nothing was counted, so this is not a zero. Ask again with one that is known."
UNKNOWN_WORD = "I do not know {field} {words}: no record {among}you can open has it."
KNOWN_VALUES = " Known {field} values here: {values}."
# In place of the list when its read failed or stopped before the first value: an empty list would say there are none.
VALUES_NOT_READ = " The {field} values there are could not be read."
OF_THE_ASKED = "of the asked source or type that "
NOT_ALL_READ = ", among the records read in the time there was"
# After "among the matches", for a list of what a count that stopped has read of them.
READ_SO_FAR = " read before the count stopped"
STATUS_BY_CATEGORY = ('For open, unfinished or finished work of every source ask state_category, not a status: open or not done is '
                      '{"not": {"field": "state_category", "in": ["done", "cancelled"]}}.')
# The same words whether the look-up ended, stopped or could not be made: that it stopped would tell that there is such an id.
UNKNOWN_IDS = ("I do not know the id {words}: I found no record you can open that has it. Take an id from "
               "knowledgegraph__search_entities, or give a person by name or email.")
UNKNOWN_RECORDS = ("I do not know the record {words} among those you can open. This condition takes record ids: get the id of a "
                   "ticket key, a name or an address from knowledgegraph__lookup_record.")
UNHELD_VALUE = "not a confirmed zero: no record you can open has the asked value of {label}"
WORD_NOT_CHECKED = "not a confirmed zero: whether any record has {field} {words} was not checked to the end"
WORDS_NOT_CHECKED = "not a confirmed zero: whether any record holds the asked words could not be checked"
ROLE_NOT_CHECKED = "not a confirmed zero: whether any record names anybody as {roles} was not checked to the end"
# The same for a number above 0: only the words under a not are looked at then, and one that none holds leaves every record in.
EXCLUDED_WORD_NOT_CHECKED = ("not confirmed: whether any record has {field} {words} was not checked to the end; if none has, "
                             "nothing is left out for it")
EXCLUDED_WORDS_NOT_CHECKED = ("not confirmed: whether any record holds the words under not could not be checked; a word none "
                              "holds leaves nothing out")
UNKNOWN_SOURCE = "I do not know a source {words}. Yours: {names}."
UNKNOWN_RECORD_TYPE = ("I do not know a record_type {words}. An issue, bug, story or task is record_type TICKET, told apart "
                       "by item_type.")
UNKNOWN_CONTAINER = ('I do not know a container "{asked}" (a team, project, space, channel or folder) among those you can '
                     "open, so nothing was counted. Containers here: {names}. Ask again with one of these names. A project, "
                     "an epic or a release that is itself a record is no container: count within it with inside.")
SEVERAL_CONTAINERS = ('"{asked}" fits several containers: {names}. Nothing was counted: ask again with the full name of one, '
                      "or with several of them.")
UNKNOWN_PERSON = 'I do not know a person "{asked}"{role} on the records you can open, so nothing was counted.'
NEAR_NAMES = "Close to that name: {names}."
MORE_PEOPLE = "These are the first by name. The name fits more people: ask with more of it."
# The time was over before everybody the name could mean was looked at. Never told as one no one has.
PERSON_UNDECIDED = ('It could not be decided in time whom "{asked}" means, so nothing was counted. This does not say that there is '
                    "no such person: ask again, or with the email or more of the name.")
KNOWN_PEOPLE = "Known {role} here, with their number of records: {names}."
NOBODY_IN_ROLE = ("No record {among}you can open names anybody as {roles}, which says nothing about the person asked. Roles people "
                  "have on them: {held}.")

# --- which people and containers a total counted --------------------------------------------------------------------

SEVERAL_PEOPLE = "{n} people, see below"
PEOPLE_COUNTED = ('The name "{asked}" fits several people and the total counts all of them: {names}. Say so, or ask again '
                  "with the email of one.")
PEOPLE_NEAR = 'Not in the total, other people with a name like "{asked}": {names}.'
PEOPLE_TAKEN = 'The name "{asked}" fits several people and the condition takes all of them: {names}.'
PEOPLE_BESIDE = 'Not part of the condition, other people with a name like "{asked}": {names}.'
SOURCE_NAMED = '"{name}" is one of your connectors: only its records are counted, not those of others of its kind.'
CONTAINERS_COUNTED = "Counted by container: {parts}."
CONTAINERS_INSIDE = (' Containers inside the asked one are counted too; "nested": false on the container condition leaves '
                     "them out.")

# --- a zero that is none --------------------------------------------------------------------------------------------

UNJUDGED_ZERO = "not a confirmed zero: {n} records could not be judged, see the lines below"
ONLY_OPEN = "only the state category open, not everything unfinished: see below"
OPEN_IS_NOT_UNFINISHED = (
    "state_category open is only what a source calls open without saying whether work has started. {rest} For all unfinished "
    'work use {{"not": {{"field": "state_category", "in": ["done", "cancelled"]}}}}.'
)
UNFINISHED_TOO = "Unfinished too and not counted: {counts}."
UNFINISHED_NOT_READ = "Whether there is other unfinished work could not be looked up."
PAST_DUE_FINISHED = (
    "Finished work is counted too: {n} of these are done or cancelled. Overdue means not done yet to most people: for that add "
    '{{"not": {{"field": "state_category", "in": ["done", "cancelled"]}}}}, or say that finished ones are among them.'
)
READ_AS = 'The word "{word}" is stored as {field} {value}.'
WORDS_WITHOUT_MATCH = "None of the matches has {field} {words}."
WORDS_WITHOUT_MATCH_READ = "None of the matches read before the count stopped has {field} {words}; one of the others may."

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
    "CONTAINERS_COUNTED",
    "CONTAINERS_INSIDE",
    "DEPTH_SENTENCE",
    "EITHER_DIRECTION",
    "EXCLUDED_WORDS_NOT_CHECKED",
    "EXCLUDED_WORD_NOT_CHECKED",
    "HIERARCHY_GUIDE",
    "INSIDE_NOT_OFFERED_MSG",
    "INSIDE_ZERO_GUARD",
    "KNOWN_PEOPLE",
    "KNOWN_VALUES",
    "LINKED_ZERO_GUARD",
    "MAX_GROUP_KEYS",
    "MAX_ZERO_GUARD_ROOTS",
    "MIXED_MEMBERSHIP_MSG",
    "MORE_PEOPLE",
    "NEAR_NAMES",
    "NOBODY_IN_ROLE",
    "NOTHING_COUNTED",
    "NOT_ALL_READ",
    "OF_THE_ASKED",
    "NOT_A_CARRIER_MSG",
    "NO_READABLE_PARENT",
    "ONLY_OPEN",
    "OPEN_IS_NOT_UNFINISHED",
    "OTHER_GROUP",
    "PAST_DUE_FINISHED",
    "PEOPLE_BESIDE",
    "PEOPLE_COUNTED",
    "PEOPLE_NEAR",
    "PEOPLE_TAKEN",
    "PERSON_NOT_MEMBER_ZERO",
    "PERSON_UNDECIDED",
    "READ_AS",
    "READ_SO_FAR",
    "ROLES_NOT_READ_YET",
    "ROLE_NOT_CHECKED",
    "ROLE_NOT_WRITTEN",
    "SEVERAL_CONTAINERS",
    "SEVERAL_PEOPLE",
    "SOURCE_NAMED",
    "STALE_MEMBERSHIP",
    "STATUS_BY_CATEGORY",
    "STOPPED_BEFORE_ANY_MSG",
    "TOP_GROUPS_CAPPED",
    "UNDECLARED_ROOT_MSG",
    "UNDECLARED_ZERO",
    "UNFINISHED_NOT_READ",
    "UNFINISHED_TOO",
    "UNHELD_VALUE",
    "UNJUDGED_ZERO",
    "UNKNOWN_CONTAINER",
    "UNKNOWN_IDS",
    "UNKNOWN_PERSON",
    "UNKNOWN_RECORDS",
    "UNKNOWN_RECORD_TYPE",
    "UNKNOWN_SOURCE",
    "UNKNOWN_WORD",
    "VALUES_NOT_READ",
    "WORDS_NOT_CHECKED",
    "WORDS_ONLY_RANKING",
    "WORDS_WITHOUT_MATCH",
    "WORDS_WITHOUT_MATCH_READ",
    "WORD_NOT_CHECKED",
    "TextStep",
    "archived_not_counted",
    "archived_not_listed",
    "count_text",
]
