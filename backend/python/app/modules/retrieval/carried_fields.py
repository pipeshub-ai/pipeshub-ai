"""For which record types we keep labels, components, releases, iterations and a state category.

A condition on one of these fields meets every record in reach, files and mails included. For a record that has no value
the answer turns on its type: we keep no labels of a file, whatever its source has, so nothing about it is open; a
ticket stored before labels were, and a mail whose labels are stored but not read, may have some, so it is not judged.
See ``docs/record-query.md``.

One table, over every ``RecordType``, decided from what the connectors store, not from the node the query reads a field
from. It is apart from ``record_types.RECORD_TYPES``, which also steers folder walks and parents: a type listed here for
its fields must not enter those.
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors
from app.models.entities import RecordType

if TYPE_CHECKING:
    from collections.abc import Mapping


class Carries(str, Enum):
    """Whether a record of a type can hold a field."""

    YES = "yes"
    NEVER = "never"  # no connector stores one for the type
    UNDECIDED = "undecided"  # one is stored and not read, or nothing says what the record is


_YES, _NEVER, _UNDECIDED = Carries.YES, Carries.NEVER, Carries.UNDECIDED

_NOTHING = {"labels": _NEVER, "component": _NEVER, "release": _NEVER, "iteration": _NEVER, "state_category": _NEVER}
_EVERY_FIELD = dict.fromkeys(_NOTHING, _YES)
_NOTHING_SAID = dict.fromkeys(_NOTHING, _UNDECIDED)
_STATE_ONLY = {**_NOTHING, "state_category": _YES}

CARRIED_FIELDS: dict[str, Mapping[str, Carries]] = {t.value: carried for t, carried in {
    RecordType.TICKET: _EVERY_FIELD,
    RecordType.CASE: _EVERY_FIELD,
    RecordType.TASK: _EVERY_FIELD,
    RecordType.PROJECT: _STATE_ONLY,
    RecordType.RELEASE: _STATE_ONLY,
    RecordType.ITERATION: _STATE_ONLY,
    RecordType.PULL_REQUEST: {**_STATE_ONLY, "labels": _YES},
    # Its closed and won flags are stored and not read as a state.
    RecordType.DEAL: {**_NOTHING, "state_category": _UNDECIDED},
    # The source's labels are stored and not read.
    RecordType.MAIL: {**_NOTHING, "labels": _UNDECIDED},
    RecordType.GROUP_MAIL: {**_NOTHING, "labels": _UNDECIDED},
    # Whether its thread is resolved is stored and not read as a state.
    RecordType.COMMENT: {**_NOTHING, "state_category": _UNDECIDED},
    RecordType.INLINE_COMMENT: {**_NOTHING, "state_category": _UNDECIDED},
    RecordType.FILE: _NOTHING,
    RecordType.CODE_FILE: _NOTHING,
    RecordType.DRIVE: _NOTHING,
    RecordType.LINK: _NOTHING,
    RecordType.WEBPAGE: _NOTHING,
    RecordType.CONFLUENCE_PAGE: _NOTHING,
    RecordType.CONFLUENCE_BLOGPOST: _NOTHING,
    RecordType.DATABASE: _NOTHING,
    RecordType.DATASOURCE: _NOTHING,
    RecordType.SHAREPOINT_PAGE: _NOTHING,
    RecordType.SHAREPOINT_LIST: _NOTHING,
    RecordType.SHAREPOINT_LIST_ITEM: _NOTHING,
    RecordType.SHAREPOINT_DOCUMENT_LIBRARY: _NOTHING,
    RecordType.MESSAGE: _NOTHING,
    RecordType.MEETING: _NOTHING,
    RecordType.PRODUCT: _NOTHING,
    RecordType.SQL_TABLE: _NOTHING,
    RecordType.SQL_COLUMN: _NOTHING,
    RecordType.SQL_VIEW: _NOTHING,
    # Its lifecycle (draft, published) is no state of work.
    RecordType.ARTIFACT: _NOTHING,
    RecordType.OTHERS: _NOTHING_SAID,
}.items()}

# The connectors whose pull requests store the source's milestone: both GitHub connectors share one pull request writer. A
# merge request stores none (GitLab), though its source may have one: the milestone of another connector's pull request
# is not known, never empty.
PULL_REQUEST_MILESTONE_CONNECTORS: frozenset[str] = frozenset({Connectors.GITHUB.value, Connectors.GITHUB_TEAMS.value})

# The connectors whose Confluence pages and blog posts store the source's labels on their Webpage node
# (app.models.page_labels). Outside it a page's labels are never carried, stored or not, so taking a connector out stops
# every answer from them; in it, a page with none stored is not known, never "no labels". A connector joins only once its
# writer and backfill have run.
PAGE_LABEL_CONNECTORS: frozenset[str] = frozenset()
PAGE_LABEL_TYPES: frozenset[str] = frozenset({RecordType.CONFLUENCE_PAGE.value, RecordType.CONFLUENCE_BLOGPOST.value})


def reads_page_labels(row: Mapping[str, Any]) -> bool:
    """Whether ``row``'s labels are read from its Webpage node: a page or blog post of a connector that stores them, with
    no ticket or pull request node (whose labels win)."""
    return (not row.get("ticket") and not row.get("pullRequest") and str(row.get("recordType")) in PAGE_LABEL_TYPES
            and str(row.get("connectorName")) in PAGE_LABEL_CONNECTORS)


_PULL_REQUEST_HOLDS = frozenset(n for n, said in CARRIED_FIELDS[RecordType.PULL_REQUEST.value].items() if said is _YES)

# A field held beside another one, by the name the table knows.
_HELD_WITH = {"iteration_id": "iteration"}


def carries(name: str, row: Mapping[str, Any]) -> Carries | None:
    """Whether ``row`` can hold the field ``name``; None for a field the table does not speak of. A record that holds a
    ticket node carries every field, one with a project node its state, one with a pull request node its state and
    labels, whatever its type, and a page of a connector in ``PAGE_LABEL_CONNECTORS`` its labels. A record without a type, or of one the table does not list, is undecided."""
    name = _HELD_WITH.get(name, name)
    if name not in _NOTHING:
        return None
    if row.get("ticket") or (name == "state_category" and row.get("project")) or (
            name in _PULL_REQUEST_HOLDS and row.get("pullRequest")) or (name == "labels" and reads_page_labels(row)):
        return Carries.YES
    return CARRIED_FIELDS.get(str(row.get("recordType")), _NOTHING_SAID)[name]


__all__ = ["CARRIED_FIELDS", "PAGE_LABEL_CONNECTORS", "PAGE_LABEL_TYPES", "PULL_REQUEST_MILESTONE_CONNECTORS", "Carries", "carries",
           "reads_page_labels"]
