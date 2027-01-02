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
from types import MappingProxyType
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


# A core field, by name, to the connectors that store it for every record of the field's types, so that a record of
# theirs holding none has none. A record of any other connector that holds none may have one: it is not known, never
# empty. A field not named here is judged by the field alone. A connector joins a set in its own reviewed change, and only
# once every record it stored before is known to be written again with the field: a ticket an older build stored holds
# none whatever its source says.
CORE_FIELD_WRITERS: Mapping[str, frozenset[str]] = MappingProxyType({
    # Each one stores the source's due date on every ticket it writes, or none where the source has none. Zendesk's
    # tickets stored before it did are not known to be written again; Salesforce stores none on a case; a custom source
    # item's fields are what its pusher sent, and one left out says nothing. JIRA PERSONAL is the name Jira Cloud personal
    # tickets synced before its rename still carry.
    "due": frozenset(c.value for c in (
        Connectors.JIRA, Connectors.JIRA_PERSONAL, Connectors.JIRA_CLOUD_PERSONAL, Connectors.JIRA_DATA_CENTER, Connectors.JIRA_DATA_CENTER_PERSONAL,
        Connectors.GITLAB, Connectors.GITLAB_PERSONAL, Connectors.LINEAR,
    )),
})

# A source time, by field name, to the connectors whose source gives none for some of their records, which they store
# empty (``Record.source_times_not_given``). A record of theirs that holds none is not known, never "no date".
SOURCE_UNDATED: Mapping[str, frozenset[str]] = MappingProxyType({
    # Dropbox gives no creation time for an item and no time at all for a folder (files.stone FileMetadata,
    # FolderMetadata; client_modified is a client's unverified clock, for display only).
    "created": frozenset({Connectors.DROPBOX.value, Connectors.DROPBOX_PERSONAL.value}),
    "updated": frozenset({Connectors.DROPBOX.value, Connectors.DROPBOX_PERSONAL.value}),
})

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


def unwritten_by_connector(name: str, connector_name: object) -> bool:
    """Whether a record of ``connector_name`` that holds no value for the core field ``name`` may have one because its
    connector is not known to store the field (``CORE_FIELD_WRITERS``), or because its source gives none for some records
    (``SOURCE_UNDATED``). False for a field neither table names."""
    connector = str(connector_name or "")
    if connector in SOURCE_UNDATED.get(name, frozenset()):
        return True
    writers = CORE_FIELD_WRITERS.get(name)
    return writers is not None and connector not in writers


__all__ = [
    "CARRIED_FIELDS",
    "CORE_FIELD_WRITERS",
    "PAGE_LABEL_CONNECTORS",
    "PAGE_LABEL_TYPES",
    "PULL_REQUEST_MILESTONE_CONNECTORS",
    "SOURCE_UNDATED",
    "Carries",
    "carries",
    "reads_page_labels",
    "unwritten_by_connector",
]
