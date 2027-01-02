"""Every field a record query may filter, group or total on, and where the
graph keeps it. See ``docs/record-query.md``.

One declaration serves the query model (which fields and values exist), the
graph providers (which property or edge holds each) and the agent tool's
description (the values a question may name). A field a record
does not carry is unknown, never "no": the engine reports how many records it
could not judge instead of treating them as non-matches.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors, EntityRelations, MimeTypes
from app.connectors.core.base.data_processor.record_people import (
    SINGLE_PERSON_EDGES,
    holds_one_person,
)
from app.models.content_state import CONTENT_STATE_PROPERTY, ContentState
from app.models.entities import DeliveryStatus, Priority, RecordType, Status
from app.models.mail_state import MAIL_FLAG_STATUSES, MAIL_IMPORTANCES
from app.models.work_state import StateCategory
from app.modules.retrieval.record_types import (
    DEAL_TYPES,
    FILE_TYPES,
    PROJECT_TYPES,
    PULL_REQUEST_TYPES,
    TICKET_TYPES,
    WORK_ITEM_TYPES,
)
from app.utils.mail_address import (
    MAIL_RECIPIENTS_STORED_MAX,
    normalise_mail_address,
    normalise_mail_domain,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.modules.record_index.packs import PackRegistry


class FieldKind(str, Enum):
    VALUE = "value"  # one of a fixed set, matched case-insensitively
    TEXT = "text"
    DATE = "date"  # epoch ms in the graph; whole UTC days in a query
    NUMBER = "number"
    PERSON = "person"
    ORGANIZATION = "organization"
    RECORD = "record"


class Store(str, Enum):
    """Which node or edge holds a field."""

    RECORD = "record"  # the Record node
    TICKET = "ticket"  # the Ticket node the record IS_OF_TYPE
    DEAL = "deal"  # the Deals node the record IS_OF_TYPE
    FILE = "file"  # the Files node the record IS_OF_TYPE
    PROJECT = "project"  # the Project node the record IS_OF_TYPE
    MAIL = "mail"  # the Mail node the record IS_OF_TYPE
    WORK = "work"  # the Ticket or Project node, whichever the record has
    EDGE = "edge"
    # The record's PARENT_CHILD parent of its own family, read with the row and kept only once the access check
    # admits it: a parent the asker cannot open reads as no parent.
    PARENT = "parent"
    DERIVED = "derived"  # computed from other fields, never stored
    # The record's root record group (a chat record's channel), found by the record's rootRecordGroupId.
    CHANNEL = "channel"
    MESSAGE = "message"  # the Message node the record IS_OF_TYPE


@dataclass(frozen=True)
class RecordField:
    name: str
    kind: FieldKind
    store: Store
    property: str | None  # the property name on that node; None for edges and derived fields
    record_types: frozenset[str] | None  # None: every record
    values: tuple[str, ...] = ()
    description: str = ""
    # Several values a record (labels, releases): "in" matches when any of
    # them is wanted, and a grouping counts the record under each.
    multi: bool = False
    # A date field some sources fill with a calendar date (a due date) stored as its UTC midnight: such a value is
    # compared as that date, so "today" is the asker's date and not their local day as instants.
    calendar_dates: bool = False
    # The key the record query row carries the value under, in the row's part for ``store`` (``ROW_SECTIONS``);
    # None: the row uses ``property``. The providers rename some properties when they build a row.
    row_key: str | None = None
    # An empty string stored for the field is read as no value.
    blank_is_missing: bool = False
    # A pull request's node holds the field too, by the same name; ``evaluate.field_value`` reads it there.
    pull_requests: bool = False
    # Stored values that say the source did not tell (a placeholder a writer stores for "not known"): read as no value
    # and judged unknown, never as a miss.
    unknown_values: tuple[str, ...] = ()
    # Every record of the field's types has a value at its source, so one stored with none is not known, not "none".
    missing_is_unknown: bool = False
    # A boolean stored on the node, offered as TRUE or FALSE (``FLAG_VALUES``); anything else stored is no value.
    flag: bool = False
    # The field that holds the same in the source's own words (by record type where there are two), named when one of those
    # words is asked of this field.
    own_words_in: str | None = None
    # Found by name when asked (describe, an error listing the fields), never listed in the tool's base text: mail
    # fields would grow every prompt for questions most installs never ask.
    lazy: bool = False

    @property
    def row_name(self) -> str | None:
        return self.row_key or self.property


DEAL_OUTCOMES = ("WON", "LOST", "OPEN")
MAIL_TYPES = frozenset({RecordType.MAIL.value, RecordType.GROUP_MAIL.value})
# What mail connectors store as the subject of a mail that has none (Outlook, Gmail). Read as no subject for ever, also
# after the writers store "" for it: older rows and older builds keep the placeholder.
NO_SUBJECT = frozenset({"", "no subject", "(no subject)"})
# The connectors whose records answer no mail field yet: each one is unknown for them, never a value and never "none".
# A connector leaves this set in its own reviewed change.
MAIL_FIELDS_NOT_ANSWERED = frozenset({Connectors.GOOGLE_MAIL.value, Connectors.GOOGLE_MAIL_WORKSPACE.value})
# Values an older build of a connector stored for "the source has none", by field and connector (as stored on the
# record). Read as not known, neither the value nor none: the stored value no longer says which it was, and a record
# keeps it until its connector reads it again. Zendesk wrote UNKNOWN for a ticket without a priority; it now writes
# none, so every UNKNOWN a Zendesk ticket holds is that older form.
OLDER_NO_VALUE_FORMS: dict[str, dict[str, frozenset[str]]] = {
    "priority": {Connectors.ZENDESK.value: frozenset({Priority.UNKNOWN.value})},
}
# The records whose labels, milestone and resolved date are read: tickets and pull requests. A pull request's status is
# not among them: GitLab stores its own words there, so its state is ``state_category``.
TICKET_OR_PULL_REQUEST_TYPES = TICKET_TYPES | PULL_REQUEST_TYPES
CHAT_TYPES = frozenset({"MESSAGE"})
CHANNEL_TYPES = ("PUBLIC", "PRIVATE", "DM", "GROUP_DM")
CHANNEL_SHARINGS = ("EXTERNAL", "ORG", "NONE")
FLAG_VALUES = ("TRUE", "FALSE")
WRITER_KINDS = ("HUMAN", "APP", "MIXED")
# The posting apps' names, beside their keys in the row's message part: a posting_app condition matches either.
POSTING_APP_NAMES_ROW_KEY = "appNames"

def by_name(fields: tuple[RecordField, ...]) -> dict[str, RecordField]:
    """The registry, keyed by name. A taken name raises: a dict built from the tuple would keep the later field and
    drop the earlier one unseen."""
    out: dict[str, RecordField] = {}
    for f in fields:
        if f.name in out:
            raise ValueError(f"record field {f.name!r} is registered twice")
        out[f.name] = f
    return out


FIELDS: dict[str, RecordField] = by_name((
    RecordField("source", FieldKind.VALUE, Store.RECORD, "connectorName", None,
                description="the system the record came from, e.g. JIRA, ZENDESK, SALESFORCE"),
    RecordField("record_type", FieldKind.VALUE, Store.RECORD, "recordType", None,
                description="TICKET (an issue, ticket, task or story from a tracker or help desk), CASE, DEAL, PROJECT, "
                            "RELEASE (a version or milestone), ITERATION (a sprint or cycle), FILE, MAIL, MESSAGE, ..."),
    RecordField("container", FieldKind.RECORD, Store.RECORD, "recordGroupId", None,
                description="a container: a Jira project, Linear team, queue, channel, folder or account; nested "
                            "ones included. A Linear project is a PROJECT record, not a container"),
    RecordField("created", FieldKind.DATE, Store.RECORD, "sourceCreatedAtTimestamp", None, row_key="createdAt"),
    RecordField("updated", FieldKind.DATE, Store.RECORD, "sourceLastModifiedTimestamp", None,
                row_key="updatedAt"),
    RecordField("status", FieldKind.VALUE, Store.TICKET, "status", TICKET_TYPES, tuple(s.value for s in Status),
                description="a ticket's status normalised across systems; a pull request's state is state_category",
                own_words_in="source_status"),
    RecordField("source_status", FieldKind.TEXT, Store.TICKET, "sourceStatus", TICKET_TYPES,
                description="the status as the source system names it"),
    RecordField("priority", FieldKind.VALUE, Store.TICKET, "priority", TICKET_TYPES, tuple(p.value for p in Priority)),
    RecordField("resolved", FieldKind.DATE, Store.TICKET, "resolvedAtTimestamp", TICKET_OR_PULL_REQUEST_TYPES,
                row_key="resolvedAt", pull_requests=True,
                description="when a ticket was resolved; when a pull request was closed or merged"),
    RecordField("due", FieldKind.DATE, Store.TICKET, "dueDateTimestamp", TICKET_TYPES, calendar_dates=True,
                row_key="dueAt"),
    RecordField("state_category", FieldKind.VALUE, Store.WORK, "stateCategory", WORK_ITEM_TYPES,
                tuple(c.value for c in StateCategory),
                description="the source's status mapped to a category every source shares: "
                            + ", ".join(c.value for c in StateCategory),
                own_words_in="source_status for a ticket, project_status for a project, release or iteration"),
    RecordField("content_state", FieldKind.VALUE, Store.RECORD, CONTENT_STATE_PROPERTY, None,
                tuple(c.value for c in ContentState),
                description="whether a page or document is live at its source: "
                            + ", ".join(c.value for c in ContentState)
                            + ". Archived records are left out unless the query names this field. To count every record,"
                            " add it to describe; a condition on it leaves out records with no stored state, as most"
                            " sources store none"),
    # No fixed values: a connector may store its own type name, which a query must still reach.
    RecordField("item_type", FieldKind.VALUE, Store.TICKET, "type", TICKET_TYPES,
                description="the item type the source stores: EPIC, FEATURE, STORY, BUG, TASK, ..."),
    RecordField("labels", FieldKind.VALUE, Store.TICKET, "labels", TICKET_OR_PULL_REQUEST_TYPES, multi=True,
                pull_requests=True, description="the labels of a ticket or pull request"),
    RecordField("component", FieldKind.VALUE, Store.TICKET, "components", TICKET_TYPES, multi=True,
                description="the components the source files the item under"),
    RecordField("release", FieldKind.VALUE, Store.TICKET, "fixVersions", TICKET_TYPES, multi=True,
                description="the fix versions or releases the source lists"),
    RecordField("iteration", FieldKind.VALUE, Store.TICKET, "iterations", TICKET_TYPES, multi=True,
                description="the iterations the source lists (Jira sprints, Linear cycles, GitLab iterations)"),
    RecordField("milestone", FieldKind.VALUE, Store.TICKET, "milestone", TICKET_OR_PULL_REQUEST_TYPES,
                description="the milestone the source sets on a ticket or pull request", blank_is_missing=True,
                pull_requests=True),
    RecordField("points", FieldKind.NUMBER, Store.TICKET, "storyPoints", TICKET_TYPES,
                description="the normalised estimate, one number per item: the source's story points, estimate or "
                            "weight; where a source has several estimate fields it can combine them (the first one "
                            "filled). A source's own estimate field by its exact name is an attribute"),
    RecordField("project_status", FieldKind.TEXT, Store.PROJECT, "status", PROJECT_TYPES,
                description="a project's, release's or iteration's status as its source names it"),
    RecordField("health", FieldKind.VALUE, Store.PROJECT, "health", PROJECT_TYPES,
                description="a project's health as its source reports it: "
                            + ", ".join(d.value for d in DeliveryStatus if d is not DeliveryStatus.UNKNOWN)),
    RecordField("progress", FieldKind.NUMBER, Store.PROJECT, "progress", PROJECT_TYPES,
                description="the share of a project's work done, 0 to 1"),
    RecordField("start_date", FieldKind.DATE, Store.PROJECT, "startDateTimestamp", PROJECT_TYPES,
                description="when a project, release or iteration starts", calendar_dates=True, row_key="startAt"),
    RecordField("target_date", FieldKind.DATE, Store.PROJECT, "targetDateTimestamp", PROJECT_TYPES,
                description="the target date the source stores for a project, release or iteration",
                calendar_dates=True, row_key="targetAt"),
    RecordField("completed", FieldKind.DATE, Store.PROJECT, "completedAtTimestamp", PROJECT_TYPES,
                description="when a project, release or iteration finished", row_key="completedAt"),
    RecordField("amount", FieldKind.NUMBER, Store.DEAL, "amount", DEAL_TYPES),
    # Matched whole: a word of a subject asked as the subject would be an exact zero that is wrong. A connector's
    # placeholder for no subject reads as none (``subject_or_none``).
    RecordField("subject", FieldKind.TEXT, Store.MAIL, "subject", MAIL_TYPES, lazy=True,
                description="a mail's whole subject line, matched whole (case ignored); never one word of it"),
    # The address fields hold the stored form of ``app.utils.mail_address``; a question's value is put in the same form
    # (``mail_query_value``) and compared whole. Absent is unknown: none of them is written as null, and mail stored
    # before its connector wrote them holds none.
    RecordField("sender_address", FieldKind.VALUE, Store.MAIL, "fromAddress", MAIL_TYPES, missing_is_unknown=True,
                lazy=True, blank_is_missing=True, description="the whole address a mail is from (name@domain), as written; never a name"),
    RecordField("sender_domain", FieldKind.VALUE, Store.MAIL, "fromDomain", MAIL_TYPES, missing_is_unknown=True,
                lazy=True, blank_is_missing=True, description="the domain of the address a mail is from (acme.com); a subdomain is another "
                                       "domain; a company's name is not its domain"),
    # To and Cc, never Bcc: a Bcc list is only on the sender's copy.
    RecordField("recipient_address", FieldKind.VALUE, Store.MAIL, "toAddresses", MAIL_TYPES, multi=True,
                missing_is_unknown=True, lazy=True,
                description="the whole addresses a mail is to or copied to (To and Cc, not Bcc); \"in\" matches any"),
    RecordField("recipient_domain", FieldKind.VALUE, Store.MAIL, "recipientDomains", MAIL_TYPES, multi=True,
                missing_is_unknown=True, lazy=True,
                description="the domains of a mail's To and Cc addresses; \"in\" matches any"),
    RecordField("has_attachment", FieldKind.VALUE, Store.MAIL, "hasAttachments", MAIL_TYPES, ("TRUE", "FALSE"),
                missing_is_unknown=True, lazy=True,
                description="whether a mail has a real attachment (inline pictures are not); TRUE can hold with no "
                            "file record (an attached mail or link) and FALSE with one (a logo); a chat record's file is "
                            "has_file"),
    # The mail's own state in its mailbox (app.models.mail_state). Absent is unknown: a connector that does not write
    # it, and a mail stored before its connector did, holds none.
    RecordField("is_read", FieldKind.VALUE, Store.MAIL, "isRead", MAIL_TYPES, FLAG_VALUES, flag=True,
                missing_is_unknown=True, lazy=True,
                description="TRUE for a mail marked read in its mailbox, FALSE for one still unread"),
    RecordField("flag_status", FieldKind.VALUE, Store.MAIL, "flagStatus", MAIL_TYPES, MAIL_FLAG_STATUSES,
                missing_is_unknown=True, lazy=True,
                description="a mail's follow-up flag in its mailbox: FLAGGED (to follow up), COMPLETE (flag marked "
                            "done) or NONE (not flagged)"),
    RecordField("importance", FieldKind.VALUE, Store.MAIL, "importance", MAIL_TYPES, MAIL_IMPORTANCES,
                missing_is_unknown=True, lazy=True,
                description="the importance the sender set on a mail: HIGH, NORMAL or LOW"),
    # Composed at read from the mailbox and the source's thread id, so the key never mixes two mailboxes' threads.
    RecordField("thread", FieldKind.VALUE, Store.MAIL, "threadId", MAIL_TYPES, missing_is_unknown=True, lazy=True,
                description="a mail's thread, as the key a result shows (pass it back as it is); name a thread to a "
                            "person by its subject"),
    RecordField("close_date", FieldKind.DATE, Store.DEAL, "closeDate", DEAL_TYPES, calendar_dates=True),
    RecordField("deal_outcome", FieldKind.VALUE, Store.DERIVED, None, DEAL_TYPES, DEAL_OUTCOMES,
                description="WON, LOST or OPEN, from the deal's closed and won flags"),
    RecordField("resolution_days", FieldKind.NUMBER, Store.DERIVED, None, TICKET_TYPES,
                description="whole days from created to resolved"),
    # A file's own facts, as its connector stores them on every file: no source call reads them.
    # GitLab stores "unknown" for a name without an extension it could tell.
    RecordField("extension", FieldKind.VALUE, Store.FILE, "extension", FILE_TYPES, blank_is_missing=True,
                unknown_values=("unknown",),
                description="a file's extension, from its name, lower case without the dot: pdf, docx, png, ...; a "
                            "folder or a file whose name has no dot has none"),
    # The unit is in the name: the tool description lists names only, so a model that sees "size" sends 10 for 10 MB.
    RecordField("size_bytes", FieldKind.NUMBER, Store.RECORD, "sizeInBytes", FILE_TYPES, missing_is_unknown=True,
                description="a file's size as a whole number of bytes, as its source reports it; convert the user's "
                            "unit (1 KB = 1,000 bytes, 1 MB = 1,000,000 bytes, unless they say KiB or MiB); a folder "
                            "has none, and a stored 0 is not known (many sources give no size)"),
    # A folder is a FILE record whose file node stores isFile false: no other field tells it from a file, so a count
    # of files by record type alone counts its subfolders too. Read as TRUE for a folder; a file record with no
    # boolean stored (no file node read) is not known, never FALSE.
    RecordField("is_folder", FieldKind.VALUE, Store.FILE, "isFile", FILE_TYPES, FLAG_VALUES, flag=True,
                missing_is_unknown=True, lazy=True,
                description="TRUE for a folder, FALSE for a file; a count or list of files (in a folder too) adds "
                            "is_folder in [FALSE] so the folders are left out; not known for a file record whose "
                            "file node is not stored"),
    RecordField("mime_type", FieldKind.VALUE, Store.RECORD, "mimeType", FILE_TYPES,
                unknown_values=(MimeTypes.UNKNOWN.value,), missing_is_unknown=True,
                description="a file's media type as its source reports it, lower case: application/pdf, image/png, "
                            "...; a source's own document types keep their own (application/vnd.google-apps.document)"),
    # Every channel has a kind and a sharing at its source: a channel group stored before they were read holds none, and
    # that is not known, never "none".
    RecordField("channel_type", FieldKind.VALUE, Store.CHANNEL, "channelType", CHAT_TYPES, CHANNEL_TYPES,
                missing_is_unknown=True,
                description="the kind of chat conversation a message is in: PUBLIC or PRIVATE channel, DM (two people) "
                            "or GROUP_DM; not known for a channel stored before it was read"),
    RecordField("shared_channel", FieldKind.VALUE, Store.CHANNEL, "channelSharing", CHAT_TYPES, CHANNEL_SHARINGS,
                missing_is_unknown=True,
                description="whether a message's chat conversation is shared: EXTERNAL (with another organisation), "
                            "ORG (across workspaces of one organisation) or NONE; not known for a channel stored before "
                            "it was read"),
    # Every chat record is in a thread or not at its source: a message node saved before inThread was written is not known.
    RecordField("in_thread", FieldKind.VALUE, Store.MESSAGE, "inThread", CHAT_TYPES, FLAG_VALUES, flag=True,
                missing_is_unknown=True,
                description="TRUE for a chat record that is part of a thread (its replies, and the thread's copy of "
                            "the message that started it), FALSE for one posted in the channel itself"),
    RecordField("has_file", FieldKind.VALUE, Store.MESSAGE, "hasAttachments", CHAT_TYPES, FLAG_VALUES, flag=True,
                missing_is_unknown=True,
                description="TRUE for a chat record any of whose messages carries a file, FALSE for one none of whose "
                            "messages does; not known for most records saved before it was read; a mail's attachment is "
                            "has_attachment"),
    RecordField("has_link", FieldKind.VALUE, Store.MESSAGE, "hasLinks", CHAT_TYPES, FLAG_VALUES, flag=True,
                missing_is_unknown=True,
                description="TRUE for a chat record any of whose messages links a web address (not a mention, a "
                            "channel or a mail address); not known for records saved before it was read"),
    RecordField("edited", FieldKind.VALUE, Store.MESSAGE, "hasEdits", CHAT_TYPES, FLAG_VALUES, flag=True,
                missing_is_unknown=True,
                description="TRUE for a chat record any of whose messages was edited after it was posted; not known "
                            "for records saved before it was read"),
    RecordField("writer_kind", FieldKind.VALUE, Store.MESSAGE, "writerKind", CHAT_TYPES, WRITER_KINDS,
                missing_is_unknown=True,
                description="who posted a chat record's messages: HUMAN (people only), APP (apps only) or MIXED (both); "
                            "leave app noise out with in [HUMAN, MIXED]; not known for records saved before it was read"),
    RecordField("posting_app", FieldKind.VALUE, Store.MESSAGE, "appIds", CHAT_TYPES, multi=True, missing_is_unknown=True,
                description="an app that posted in a chat record, by the name it posts under or the group value a "
                            "breakdown gives (app:<key>); a name matches records stored under that name, a group value "
                            "follows that one app across a rename; none for records people alone wrote"),
    RecordField("person", FieldKind.PERSON, Store.EDGE, None, None,
                description="a person in a role on the record"),
    RecordField("organization", FieldKind.ORGANIZATION, Store.EDGE, None, None,
                description="an organisation the record is for or names"),
    RecordField("linked_to", FieldKind.RECORD, Store.EDGE, None, None,
                description="another record this one links to, in either direction"),
    RecordField("parent", FieldKind.RECORD, Store.PARENT, None, None, row_key="parent",
                description="the record directly above this one in its source's hierarchy (a story's epic, a "
                            'sub-task\'s story, a page\'s parent page): "in": [record ids] is their direct children '
                            '(as inside at depth 1), "missing": true is records with no parent you can open'),
))

# Fields only an extension's resolution names, never offered to the model. They
# are kept out of FIELDS, so the find_records description, describe, the record
# index and domain-pack aliases never list them; only their exact name reaches them.
INTERNAL_FIELDS: dict[str, RecordField] = by_name((
    RecordField("iteration_id", FieldKind.VALUE, Store.TICKET, "iterationIds", TICKET_TYPES, multi=True,
                description="the external record ids of the ITERATION records a ticket's iterations name"),
))
if _shared := set(FIELDS) & set(INTERNAL_FIELDS):
    raise ValueError(f"record fields {sorted(_shared)!r} are both offered and internal")

# A file's own facts: a question on one is about files, so it scans FILE records only (``pushdown``).
FILE_FIELDS: frozenset[str] = frozenset({"extension", "size_bytes", "mime_type", "is_folder"})

# The record types whose own fields are found by describing the type (``describe=["MAIL"]``), not listed in the tool.
LAZY_TYPES: frozenset[str] = frozenset(
    t for f in FIELDS.values() if f.lazy and f.record_types is not None for t in f.record_types)

# The mail fields a question normalises and compares whole: the stored forms are exact, so case is never folded.
MAIL_ADDRESS_FIELDS: frozenset[str] = frozenset({"sender_address", "recipient_address"})
MAIL_DOMAIN_FIELDS: frozenset[str] = frozenset({"sender_domain", "recipient_domain"})
MAIL_EXACT_FIELDS: frozenset[str] = MAIL_ADDRESS_FIELDS | MAIL_DOMAIN_FIELDS | {"has_attachment", "thread"}
# The Mail node's recipient lists ``recipient_address`` reads together.
MAIL_RECIPIENT_PROPERTIES: tuple[str, ...] = ("toAddresses", "ccAddresses")
# The stored lists a writer cuts at ``MAIL_RECIPIENTS_STORED_MAX``: one that long may lack a recipient the mail has.
MAIL_CUT_LISTS: frozenset[str] = frozenset({"recipient_address", "recipient_domain"})
MAIL_LIST_CUT_AT = MAIL_RECIPIENTS_STORED_MAX
# Every stored list a recipient answer reads: recipientDomains is built from To and Cc, so a gap in either is a gap in it.
MAIL_RECIPIENT_LISTS: tuple[str, ...] = (*MAIL_RECIPIENT_PROPERTIES, "recipientDomains")
# True on a mail whose To or Cc named an entry that is not an address; written beside the lists, never for Bcc.
RECIPIENTS_PARTIAL_PROPERTY = "recipientsPartial"
# The mail schema stores the mark, and a writer of the lists writes it beside them, so its absence beside a stored list
# reads as partial. Kept as one switch so every reader and store prune turn together.
RECIPIENTS_PARTIAL_STORED = True


def recipients_may_be_missing(mail: Mapping[str, Any]) -> bool:
    """Whether a mail may have a recipient its stored lists do not hold: a list is absent or at the writers' cut, or
    (once stored) the partial mark is not false. The one rule every recipient reader and store prune keeps."""
    if any(not isinstance(mail.get(p), list) or len(mail[p]) >= MAIL_LIST_CUT_AT for p in MAIL_RECIPIENT_LISTS):
        return True
    return RECIPIENTS_PARTIAL_STORED and mail.get(RECIPIENTS_PARTIAL_PROPERTY) is not False


def recipients_partial_stored() -> bool:
    """Whether a store prune reads the partial mark; read at call time, so the switch is one constant."""
    return RECIPIENTS_PARTIAL_STORED
THREAD_KEY_SEPARATOR = ":"

# The part of a record query row that holds each node's fields; a ``Store.RECORD`` field is on the row itself.
ROW_SECTIONS: dict[Store, str] = {Store.TICKET: "ticket", Store.PROJECT: "project", Store.DEAL: "deal", Store.FILE: "file", Store.MAIL: "mail",
                                  Store.CHANNEL: "channel", Store.MESSAGE: "message"}
# A chat record's own fields: a question on one is about chat messages, so it scans MESSAGE records only (``pushdown``).
CHAT_FIELDS: frozenset[str] = frozenset(f.name for f in FIELDS.values() if f.store in (Store.CHANNEL, Store.MESSAGE))

# What each of those parts, and those of a pull request and a page, holds: the name in the row -> the property on the node. The one place
# that says so: the row reads of Neo4j and PostgreSQL and their counts of rows (``record_query.folded``) are built from it. Spelled out, not
# derived, so the query-text guard can prove that what it writes into a statement is a closed set.
ROW_NODES: dict[str, dict[str, str]] = {
    "ticket": {
        "status": "status", "sourceStatus": "sourceStatus", "priority": "priority", "resolvedAt": "resolvedAtTimestamp",
        "dueAt": "dueDateTimestamp", "stateCategory": "stateCategory", "type": "type", "labels": "labels", "milestone": "milestone",
        "fixVersions": "fixVersions", "components": "components", "iterations": "iterations", "iterationIds": "iterationIds",
        "storyPoints": "storyPoints",
    },
    "project": {
        "status": "status", "priority": "priority", "leadName": "leadName", "health": "health", "progress": "progress",
        "startAt": "startDateTimestamp", "targetAt": "targetDateTimestamp", "completedAt": "completedAtTimestamp",
        "stateCategory": "stateCategory",
    },
    "pullRequest": {
        "status": "status", "stateCategory": "stateCategory", "labels": "labels", "milestone": "milestone",
        "closedAt": "closedAtTimestamp", "mergedAt": "mergedAtTimestamp",
    },
    "deal": {"amount": "amount", "closeDate": "closeDate", "isWon": "isWon", "isClosed": "isClosed"},
    "file": {"extension": "extension", "isFile": "isFile", "sizeInBytes": "sizeInBytes"},
    "mail": {
        "subject": "subject", "fromAddress": "fromAddress", "fromDomain": "fromDomain", "toAddresses": "toAddresses",
        "ccAddresses": "ccAddresses", "recipientDomains": "recipientDomains", "hasAttachments": "hasAttachments", "isDraft": "isDraft",
        "mailboxId": "mailboxId", "threadId": "threadId", "recipientsPartial": "recipientsPartial", "isRead": "isRead",
        "flagStatus": "flagStatus", "importance": "importance",
    },
    "message": {
        "inThread": "inThread", "hasAttachments": "hasAttachments", "hasLinks": "hasLinks", "hasEdits": "hasEdits",
        "writerKind": "writerKind", "appIds": "appIds", "appNames": "appNames",
    },
    "webpage": {"labels": "labels", "labelsReadAt": "labelsReadAt"},
    # Not a node of the record's own type: its root record group (``Store.CHANNEL``).
    "channel": {"channelType": "channelType", "channelSharing": "channelSharing"},
}


def row_node_values(section: str, node: str) -> str:
    """The part ``section`` read off the variable ``node``, as the inside of a map in Cypher."""
    return ", ".join(f"{name}: {node}.{prop}" for name, prop in ROW_NODES[section].items())


# Other names a question may use for a field or a record type: a source's own name for it. A domain pack may add
# aliases (``app.modules.record_index.packs``); these always win over them.
FIELD_ALIASES: dict[str, str] = {
    "issue_type": "item_type", "label": "labels", "components": "component",
    "fix_version": "release", "fix_versions": "release", "releases": "release",
    "sprint": "iteration", "cycle": "iteration", "iterations": "iteration",
    "size": "size_bytes", "file_size": "size_bytes", "file_extension": "extension",
    "media_type": "mime_type", "content_type": "mime_type",
}
# No alias lands a source's own field name on a field that may combine several source fields (``points``): a question
# about that one source field would get the combined number. The source field stays reachable as an attribute.

# Words a question uses for the hierarchy; ``describe`` answers them with how to ask for it. Not field aliases: a
# child is the inverse of a parent, so ``{"field": "child"}`` must not read as ``parent``.
HIERARCHY_WORDS: frozenset[str] = frozenset({
    "parent", "epic", "epics", "sub-task", "sub-tasks", "subtask", "subtasks", "sub_task", "sub_tasks", "child",
    "children", "sub-issue", "sub-issues", "subissue", "subissues", "sub_issue", "sub_issues",
})
# ``story`` is not a record type, it is an item_type.
RECORD_TYPE_ALIASES: dict[str, str] = {"ISSUE": "TICKET"}
# A word many trackers use for a value of a field with fixed values, and the value the connectors store for it.
VALUE_ALIASES: dict[str, dict[str, str]] = {"priority": {"URGENT": Priority.HIGHEST.value}}
# The list fields of a ticket or pull request node, which the carried-fields table and the list prune answer for. A
# mail's recipient lists and a chat record's posting apps are multi too, but their own node says whether they are
# stored (absent is unknown).
LIST_FIELDS: tuple[str, ...] = tuple(f.name for f in FIELDS.values()
                                     if f.multi and f.store not in (Store.MAIL, Store.MESSAGE))

# A role a question names, and the one edge type that holds it. The one list
# of person roles, in the order find_records_by_person offers them: the record
# query, find_records_by_person and the graph providers' direction tables all
# read it.
ROLE_EDGES: dict[str, tuple[str, ...]] = {
    "assignee": (EntityRelations.ASSIGNED_TO.value,),
    "reporter": (EntityRelations.REPORTED_BY.value,),
    "creator": (EntityRelations.CREATED_BY.value,),
    "author": (EntityRelations.AUTHORED_BY.value,),
    "owner": (EntityRelations.OWNED_BY.value,),
    "editor": (EntityRelations.LAST_MODIFIED_BY.value,),
    "shared_with": (EntityRelations.SHARED_WITH.value,),
    "reviewer": (EntityRelations.REVIEWED_BY.value,),
    "recipient": (EntityRelations.ADDRESSED_TO.value,),
    "lead": (EntityRelations.LEAD_BY.value,),
    "mentioned": (EntityRelations.MENTIONED_IN.value,),
    "involved": (EntityRelations.INVOLVED_IN.value,),
    "commenter": (EntityRelations.COMMENTED_BY.value,),
}
# Roles a record holds one person in: the connectors' writer (``record_people.SINGLE_PERSON_EDGES``) links at most
# one person per record in each. Someone else in one of them rules a person out; in any other role (several
# assignees, recipients, reviewers, owners, people shared with, and the 100-edge cap) it does not.
SINGLE_PERSON_ROLES: frozenset[str] = frozenset(
    role for role, edges in ROLE_EDGES.items() if all(EntityRelations(e) in SINGLE_PERSON_EDGES for e in edges)
)


def holds_one_person_in_role(role: str | None, record_type: object, connector: object) -> bool:
    """Whether a record of ``record_type`` from ``connector`` holds at most one person in ``role``: true of a role in
    ``SINGLE_PERSON_ROLES`` except where the source's record holds several writers (a Slack chat record's authors)."""
    edges = ROLE_EDGES.get(role) if role else None
    return bool(edges) and all(holds_one_person(EntityRelations(e), record_type, connector) for e in edges)


def writers_may_lack_edges(edges: Iterable[str], record_type: object, connector: object) -> bool:
    """Whether one of ``edges`` holds several writers on a record of ``record_type`` from ``connector`` though it holds
    one person elsewhere (a Slack chat record's authors). The writer links only the writers that resolve to a person,
    so there no edge of it never says nobody holds it."""
    return any(EntityRelations(e) in SINGLE_PERSON_EDGES
               and not holds_one_person(EntityRelations(e), record_type, connector) for e in edges)


# Other names a question may use for a role.
ROLE_ALIASES: dict[str, str] = {"participant": "involved", "commented": "commenter"}
# Edges stored person -> record (Slack threads, extracted mentions); every
# other person edge is stored record -> person.
EDGES_FROM_PERSON: frozenset[str] = frozenset({
    EntityRelations.MENTIONED_IN.value, EntityRelations.INVOLVED_IN.value,
})
PERSON_EDGES: tuple[str, ...] = tuple(dict.fromkeys(e for edges in ROLE_EDGES.values() for e in edges))
PERSON_EDGES_TO_PERSON: tuple[str, ...] = tuple(e for e in PERSON_EDGES if e not in EDGES_FROM_PERSON)
PERSON_EDGES_FROM_PERSON: tuple[str, ...] = tuple(e for e in PERSON_EDGES if e in EDGES_FROM_PERSON)
ROLE_OF_EDGE: dict[str, str] = {edge: role for role, edges in ROLE_EDGES.items() for edge in edges}
ORGANIZATION_EDGES: tuple[str, ...] = (EntityRelations.FOR_ACCOUNT.value, EntityRelations.MENTIONS.value)


def canonical_field(name: str) -> str:
    """``name`` as the registry names it (case and other names folded); a
    ValueError names the fields there are."""
    if name in INTERNAL_FIELDS:
        return name
    key = name.strip().lower()
    if key in FIELD_ALIASES:
        key = FIELD_ALIASES[key]
    elif key not in FIELDS:
        key = _pack_aliases().field_aliases().get(key, key)
    if key not in FIELDS:
        listed = sorted(n for n, f in FIELDS.items() if not f.lazy)
        raise ValueError(f"unknown field {name!r}; fields: {', '.join(listed)}. {LAZY_FIELDS_POINTER}")
    return key


# Where the fields only one record type has are found; said wherever the fields are listed without them. It names only
# fields the registry has, so a model is never sent after one that does not exist.
LAZY_FIELDS_POINTER = 'Fields that only one record type has are not listed: pass describe=["MAIL"] (a record type) for ' \
    "mail's sender, recipient, subject, attachment, thread, read, flag and importance fields, and describe=[\"FILE\"] " \
    "for is_folder. Folders " \
    'are FILE records too: a count or list of files adds {"field": "is_folder", "in": ["FALSE"]}.'


def field(name: str) -> RecordField:
    """The declared field ``name`` (or another name of it); a ValueError names the fields there are."""
    key = canonical_field(name)
    return INTERNAL_FIELDS.get(key) or FIELDS[key]


def canonical_record_type(value: str) -> str:
    """A record type as stored: ``issue`` is ``TICKET``. The core's names win; then a domain pack's aliases."""
    key = value.strip().upper().replace(" ", "_").replace("-", "_")
    if key in RECORD_TYPE_ALIASES:
        return RECORD_TYPE_ALIASES[key]
    return _pack_aliases().record_type_aliases().get(key, key)


def _pack_aliases() -> PackRegistry:
    # Imported here: the pack contract imports this module for its core names.
    from app.modules.record_index.packs import pack_registry

    return pack_registry()


def canonical_role(role: str) -> str:
    """``role`` as the registry names it (case and old names folded); a
    ValueError names the roles there are."""
    name = role.strip().lower()
    name = ROLE_ALIASES.get(name, name)
    if name not in ROLE_EDGES:
        raise ValueError(f"unknown role {role!r}; roles: {', '.join(ROLE_EDGES)}")
    return name


def role_edges(role: str | None) -> tuple[str, ...]:
    """The edge types for ``role``; every person edge when no role is given."""
    if role is None:
        return PERSON_EDGES
    return ROLE_EDGES[canonical_role(role)]



def subject_or_none(value: object) -> object:
    """A stored mail subject as the record query and the record index read it, as stored: None for none or a
    placeholder for none."""
    if value is None or str(value).strip().casefold() in NO_SUBJECT:
        return None
    return value


def answers_mail_fields(connector_name: object) -> bool:
    """Whether a record of ``connector_name`` (as stored on the record) may answer a mail field."""
    return str(connector_name or "") not in MAIL_FIELDS_NOT_ANSWERED


def older_no_value_form(name: str, connector_name: object, value: object) -> bool:
    """Whether ``value``, stored for the field ``name`` by ``connector_name``, is a form an older build of that connector
    wrote for no value (``OLDER_NO_VALUE_FORMS``)."""
    forms = OLDER_NO_VALUE_FORMS.get(name, {}).get(str(connector_name or ""))
    return bool(forms) and isinstance(value, str) and value in forms


def mail_query_value(name: str, value: str) -> str | None:
    """A question's value of the mail field ``name`` in the form the field stores: an address or a domain in the one
    stored form (``app.utils.mail_address``), a thread key as given; None when ``value`` is not one."""
    if name in MAIL_ADDRESS_FIELDS:
        return normalise_mail_address(value)
    if name in MAIL_DOMAIN_FIELDS:
        return normalise_mail_domain(value.strip().removeprefix("@"))
    if name == "thread":
        mailbox, sep, thread = value.strip().partition(THREAD_KEY_SEPARATOR)
        return f"{mailbox}{sep}{thread}" if sep and mailbox and thread else None
    return value


def thread_key(mailbox_id: object, thread_id: object) -> str | None:
    """The thread key ``<mailboxId>:<threadId>``; None when either is not stored, or the mailbox id holds the separator
    (the key is split on the first one)."""
    if not isinstance(mailbox_id, str) or not isinstance(thread_id, str) or not mailbox_id or not thread_id:
        return None
    if THREAD_KEY_SEPARATOR in mailbox_id:
        return None
    return f"{mailbox_id}{THREAD_KEY_SEPARATOR}{thread_id}"


def split_thread_key(key: str) -> tuple[str, str]:
    """A thread key's mailbox id and thread id, split on the first separator."""
    mailbox, _, thread = key.partition(THREAD_KEY_SEPARATOR)
    return mailbox, thread

__all__ = [
    "DEAL_OUTCOMES",
    "EDGES_FROM_PERSON",
    "FIELDS",
    "FLAG_VALUES",
    "FIELD_ALIASES",
    "FILE_FIELDS",
    "HIERARCHY_WORDS",
    "LAZY_FIELDS_POINTER",
    "LAZY_TYPES",
    "LIST_FIELDS",
    "MAIL_ADDRESS_FIELDS",
    "MAIL_CUT_LISTS",
    "MAIL_DOMAIN_FIELDS",
    "MAIL_EXACT_FIELDS",
    "MAIL_FIELDS_NOT_ANSWERED",
    "OLDER_NO_VALUE_FORMS",
    "MAIL_LIST_CUT_AT",
    "MAIL_RECIPIENT_LISTS",
    "MAIL_RECIPIENT_PROPERTIES",
    "RECIPIENTS_PARTIAL_PROPERTY",
    "RECIPIENTS_PARTIAL_STORED",
    "recipients_may_be_missing",
    "recipients_partial_stored",
    "MAIL_TYPES",
    "THREAD_KEY_SEPARATOR",
    "NO_SUBJECT",
    "ORGANIZATION_EDGES",
    "PERSON_EDGES",
    "PERSON_EDGES_FROM_PERSON",
    "PERSON_EDGES_TO_PERSON",
    "RECORD_TYPE_ALIASES",
    "ROLE_ALIASES",
    "ROLE_EDGES",
    "ROLE_OF_EDGE",
    "ROW_NODES",
    "ROW_SECTIONS",
    "TICKET_OR_PULL_REQUEST_TYPES",
    "CHAT_FIELDS",
    "CHAT_TYPES",
    "VALUE_ALIASES",
    "FieldKind",
    "RecordField",
    "Store",
    "answers_mail_fields",
    "canonical_field",
    "canonical_record_type",
    "canonical_role",
    "field",
    "holds_one_person_in_role",
    "mail_query_value",
    "row_node_values",
    "older_no_value_form",
    "split_thread_key",
    "thread_key",
    "writers_may_lack_edges",
    "role_edges",
    "subject_or_none",
]
