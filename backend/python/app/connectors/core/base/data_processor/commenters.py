"""Who commented on a record: which connectors write it, and which of their record types carry comments.

A ``COMMENTED_BY`` edge (record -> person) names a person who wrote at least one comment on the record that every reader
of the record can see, taken from the same comments the record's text shows. ``commenterCount`` on the record is how many
such people the connector read, so a missing edge can be told apart from a comment list nobody read
(``docs/record-query.md``, "Commenters").
"""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING

from app.config.constants.arangodb import Connectors
from app.models.entities import RecordType

if TYPE_CHECKING:
    from collections.abc import Mapping

# The connectors whose records are written with commenters. It was empty in the release whose stores first keep the
# edges and the count, so a process of the previous release never meets one it would drop. Each connector joins in its
# own reviewed change, once its comment reader is proven to read only what every reader of the record sees: Jira Cloud
# and Linear read them at sync and Confluence Cloud on the indexing stream, each from the comments its text shows.
COMMENTER_WRITERS: frozenset[Connectors] = frozenset({Connectors.JIRA, Connectors.CONFLUENCE, Connectors.LINEAR})

# Commenter edges per record, below ``record_people.MAX_LINKED_PEOPLE``: a ticket with hundreds of commenters keeps the
# first ones and its count says the rest exist.
MAX_COMMENTERS_PER_RECORD = 50

# The record property: how many people the connector read as commenters, linked or not. Absent means not read; it is
# never stored as null.
COMMENTER_COUNT_FIELD = "commenterCount"
# The record property that says the record's commenter edges may not name every commenter its source shows: true from
# its creation by a writer until its commenters are written, and after a write that left one of them without an edge.
# No store indexes it: the record query reads it as a filter on a scan it already bounds. Never stored as null.
COMMENTERS_PARTIAL_FIELD = "commentersPartial"
# The record query row's count of the record's COMMENTED_BY edges, read in the store: a row lists at most
# ``LINKED_PER_ROW`` people, so the evaluator never counts them from the row.
COMMENTER_EDGES_ROW_KEY = "commenterEdges"
# The connector node property a connector's commenter backfill writes when it has passed every stored record, and the
# version it holds. Until it is there, records stored before the connector wrote commenters may lack theirs.
COMMENTERS_BACKFILLED_FIELD = "commentersBackfilled"
# 2: the pass also settles each record's ``commentersPartial``, so a stamp at 2 says every record stored at the pass has
# its mark.
COMMENTERS_BACKFILL_VERSION = 2

_TICKET = frozenset({RecordType.TICKET.value})
_PAGES = frozenset({RecordType.CONFLUENCE_PAGE.value, RecordType.CONFLUENCE_BLOGPOST.value})
_NONE: frozenset[str] = frozenset()

# Per connector, the record types whose text shows comments. A type a connector lists can have commenters, and while
# its count is absent a missing edge is not known; any other type of a listed connector never has one. A connector not
# listed here has declared nothing, and a commenter condition on its records is always unknown.
COMMENT_RECORD_TYPES: Mapping[str, frozenset[str]] = MappingProxyType({
    **dict.fromkeys((Connectors.JIRA.value, Connectors.JIRA_PERSONAL.value, Connectors.JIRA_CLOUD_PERSONAL.value,
                     Connectors.JIRA_DATA_CENTER.value, Connectors.JIRA_DATA_CENTER_PERSONAL.value), _TICKET),
    **dict.fromkeys((Connectors.CONFLUENCE.value, Connectors.CONFLUENCE_DATA_CENTER.value,
                     Connectors.CONFLUENCE_DATA_CENTER_PERSONAL.value), _PAGES),
    # A Linear project's text shows its comments and its updates' comments; only its issues' commenters are written, so a
    # project's count stays absent and a commenter question on it is unknown.
    Connectors.LINEAR.value: frozenset({RecordType.TICKET.value, RecordType.PROJECT.value}),
    **dict.fromkeys((Connectors.GITHUB.value, Connectors.GITHUB_TEAMS.value),
                    frozenset({RecordType.TICKET.value, RecordType.PULL_REQUEST.value})),
    Connectors.ZENDESK.value: _TICKET,
    # Mail, calendars, object stores, file shares, uploads, the web and databases: none of their text holds comments.
    **dict.fromkeys((
        Connectors.GOOGLE_MAIL.value, Connectors.GOOGLE_MAIL_WORKSPACE.value, Connectors.GOOGLE_CALENDAR.value,
        Connectors.OUTLOOK.value, Connectors.OUTLOOK_INDIVIDUAL.value, Connectors.OUTLOOK_CALENDAR.value,
        Connectors.KNOWLEDGE_BASE.value, Connectors.WEB.value, Connectors.RSS.value,
        Connectors.S3.value, Connectors.MINIO.value, Connectors.CLOUDFLARE_R2.value, Connectors.GCS.value,
        Connectors.AZURE_BLOB.value, Connectors.AZURE_FILES.value,
        Connectors.LOCAL_FS.value, Connectors.LOCAL_REPO.value, Connectors.SMB.value, Connectors.CIFS.value,
        Connectors.SNOWFLAKE.value, Connectors.POSTGRESQL.value, Connectors.MARIADB.value,
        Connectors.CODING_SANDBOX.value, Connectors.DATABASE_SANDBOX.value, Connectors.IMAGE_GENERATION.value,
        Connectors.ATTACHMENTS.value,
    ), _NONE),
})


def comment_record_types(connector_name: object) -> frozenset[str] | None:
    """The record types of ``connector_name`` (as stored on a record) whose text shows comments; None when the
    connector declared nothing."""
    return COMMENT_RECORD_TYPES.get(str(connector_name or ""))


def writes_commenters(connector_name: object) -> bool:
    """Whether records of ``connector_name`` are written with their commenters."""
    return any(c.value == connector_name or c is connector_name for c in COMMENTER_WRITERS)


__all__ = [
    "COMMENTERS_BACKFILLED_FIELD",
    "COMMENTERS_BACKFILL_VERSION",
    "COMMENTER_COUNT_FIELD",
    "COMMENTER_EDGES_ROW_KEY",
    "COMMENTERS_PARTIAL_FIELD",
    "COMMENTER_WRITERS",
    "COMMENT_RECORD_TYPES",
    "MAX_COMMENTERS_PER_RECORD",
    "comment_record_types",
    "writes_commenters",
]
