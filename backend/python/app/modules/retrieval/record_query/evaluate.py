"""Evaluating a ``RecordQuery`` over candidate rows: the one place conditions,
unknowns and aggregates are decided.

The engine runs it over the rows the access check admitted; the contract
tests run it over a seeded graph's rows as the reference every provider must
equal. A row is the provider's candidate shape (``docs/record-query.md``).

Conditions use three values: a record that lacks a field a condition reads is
*unknown* for it, neither a match nor a miss. ``all_of`` is false if any part
is false, else unknown if any part is; ``any_of`` is true if any part is,
else unknown if any part is; ``not`` keeps unknown unknown. Unknown rows are
counted per field, never silently dropped.

A record of a type we keep no such field for (labels of a file) is outside
the condition, also under ``not``. Within the three values it is an unknown with
a mark; ``settle`` settles it as a miss, so it is never told as not judged.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

from app.config.constants.arangodb import EntityRelations
from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    COMMENTER_EDGES_ROW_KEY,
    comment_record_types,
)
from app.connectors.core.base.data_processor.partial_marks import AUTHORS_PARTIAL_FIELD
from app.connectors.core.base.data_processor.record_people import PARTIAL_ROLE_WRITERS
from app.connectors.core.base.data_processor.stated_assignees import states_assignees
from app.models.chat_pins import pinned_value
from app.models.content_state import ContentState
from app.models.entities import pull_request_state_category
from app.models.page_labels import (
    PAGE_LABELS_PROPERTY,
    PAGE_LABELS_READ_AT_PROPERTY,
    fresh_read_at,
)
from app.models.work_state import StateCategory, state_category_of
from app.modules.attributes.canonical import Case, canonical_keyword, keyword_set
from app.modules.retrieval.carried_fields import (
    CORE_FIELD_WRITERS,
    PULL_REQUEST_MILESTONE_CONNECTORS,
    Carries,
    carries,
    reads_page_labels,
    unwritten_by_connector,
)
from app.modules.retrieval.person_identity import (
    Viewer,
    group_people,
    label_for,
    labels_for,
    person_key,
)
from app.modules.retrieval.record_fields import (
    FIELDS,
    INTERNAL_FIELDS,
    LIST_FIELDS,
    MAIL_CUT_LISTS,
    MAIL_EXACT_FIELDS,
    MAIL_RECIPIENT_PROPERTIES,
    MAIL_TYPES,
    OLDER_NO_VALUE_FORMS,
    POSTING_APP_NAMES_ROW_KEY,
    ROLE_EDGES,
    ROLE_OF_EDGE,
    ROW_SECTIONS,
    FieldKind,
    RecordField,
    Store,
    answers_mail_fields,
    holds_one_person_in_role,
    older_no_value_form,
    recipients_may_be_missing,
    subject_or_none,
    thread_key,
    writers_may_lack_edges,
)
from app.modules.retrieval.record_fields import field as field_spec
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query import policy
from app.modules.retrieval.record_query.extensions import registry
from app.modules.retrieval.record_query.model import (
    BUILTIN_AGGREGATES,
    AllOf,
    AnyOf,
    EntityCondition,
    ExtensionCondition,
    FieldCondition,
    Group,
    LinkCondition,
    MentionCondition,
    Not,
    OrganizationCondition,
    PersonCondition,
    day_start_ms,
    is_attribute_key,
)
from app.services.graph_db.common.record_query_rows import (
    CLASSIFIED_ENTITY_TYPES,
    classification_failed,
    classification_pending,
    never_has_text,
)
from app.utils.time_conversion import utc_day, utc_month

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from app.modules.retrieval.record_query.model import Condition, RecordQuery

Row = dict[str, Any]
_DAY_MS = 86_400_000
# The unknown reason of a row that a condition only classification decides,
# when the record has not been classified yet.
NOT_CLASSIFIED = "classification"
# ... and when its classification failed: not known either, and not retried on use.
CLASSIFICATION_FAILED = "classification_failed"
# A record with no text to classify (indexing failed, unsupported, empty or off): classification will not run on it.
NO_TEXT = "no_text"
STATE_CATEGORY = "state_category"
CONTENT_STATE = "content_state"
# The unknown reason of a row a mentions condition did not find: extraction
# misses values, so no extracted mention is not "does not mention".
MENTIONS = "mentions"


def state_category(row: Row) -> str | None:
    """Where a record or project stands. A ticket stored before categories
    were (no ``stateCategory``) is categorised from its stored status as a
    write would categorise it now; a project's status names no category."""
    if ticket := row.get("ticket"):
        return ticket.get("stateCategory") or state_category_of(ticket.get("status"))
    if pull := row.get("pullRequest"):
        return pull.get("stateCategory") or pull_request_state_category(pull.get("status"))
    return (row.get("project") or {}).get("stateCategory") or None


def is_work_item(row: Row) -> bool:
    return bool(row.get("ticket") or row.get("project") or row.get("pullRequest"))


# The raw-status key of a record that has no status at all.
NO_STATUS = "(no status)"


def raw_status(row: Row) -> str:
    """A record's status as its source names it, for saying which ones map to no state category."""
    ticket, project, pull = row.get("ticket") or {}, row.get("project") or {}, row.get("pullRequest") or {}
    return str(ticket.get("sourceStatus") or ticket.get("status") or pull.get("status") or project.get("status")
               or NO_STATUS)


# The state categories of a pull request that is not closed: it has no resolved date yet, whatever its node holds.
_UNRESOLVED = frozenset({StateCategory.OPEN.value, StateCategory.NOT_STARTED.value, StateCategory.IN_PROGRESS.value})
# The state categories of a closed pull request: only these hold a resolved date.
_RESOLVED = frozenset({StateCategory.DONE.value, StateCategory.CANCELLED.value})


def _reads_pull_request(row: Row, spec: RecordField) -> bool:
    """Whether ``row``'s value for ``spec`` is read from its pull request node rather than a ticket node."""
    return spec.pull_requests and not row.get("ticket") and bool(row.get("pullRequest"))


def _pull_request_value(row: Row, spec: RecordField) -> Any:  # noqa: ANN401 - as the provider returned it
    pull = row["pullRequest"]
    if spec.name != "resolved":
        return pull.get(spec.row_name)
    if state_category(row) not in _RESOLVED:
        # A reopened pull request may still hold the date it was first closed, and one whose state is not known may be
        # such a one.
        return None
    # GitHub sets the closed date on a merge too; GitLab may set only the merged one.
    return pull.get("closedAt") or pull.get("mergedAt")


def reads_pull_request(row: Row, name: str) -> bool:
    """Whether ``row``'s value for the field ``name`` is read from its pull request node."""
    return _reads_pull_request(row, field_spec(name))


# The part of a row that holds a page's Webpage node (``carried_fields.reads_page_labels``).
PAGE_ROW_SECTION = "webpage"


def _reads_page(row: Row, spec: RecordField) -> bool:
    """Whether ``row``'s value for ``spec`` is read from its Webpage node: the labels of a page whose connector stores them."""
    return spec.name == "labels" and reads_page_labels(row)


def reads_page(row: Row, name: str) -> bool:
    """Whether ``row``'s value for the field ``name`` is read from its Webpage node."""
    return _reads_page(row, field_spec(name))


def _page_value(row: Row) -> list[Any] | None:
    """A page's stored labels when they were read recently enough to be exact (``page_labels.fresh_read_at``); else
    None, so a page whose labels were not read, or were read too long ago, stays not known rather than "no labels"."""
    page = row.get(PAGE_ROW_SECTION) or {}
    labels = page.get(PAGE_LABELS_PROPERTY)
    if not isinstance(labels, list) or fresh_read_at(page.get(PAGE_LABELS_READ_AT_PROPERTY)) is None:
        return None
    return labels


def _pull_request_unwritten(row: Row, spec: RecordField) -> bool:
    """Whether a pull request without a value for ``spec`` may have one: a milestone its connector does not store, or
    a resolved date it lacks though it is closed or its state is not known. An open one has no resolved date."""
    if spec.name == "milestone":
        return str(row.get("connectorName")) not in PULL_REQUEST_MILESTONE_CONNECTORS
    if spec.name == "resolved":
        return state_category(row) not in _UNRESOLVED
    return carries(spec.name, row) is not Carries.NEVER


def _pull_request_may_hold(row: Row, spec: RecordField) -> bool:
    """Whether a pull request holding no value for ``spec`` may have one, judged as a value condition judges it
    (``_not_written``): also one whose node is not written yet. A ticket's answer is not this one's."""
    if not spec.pull_requests or row.get("ticket"):  # asked first: no other field needs the pull request node read
        return False
    return (bool(row.get("pullRequest")) or row.get("recordType") == "PULL_REQUEST") and _not_written(spec, row)


def stored_value(row: Row, spec: RecordField) -> Any:  # noqa: ANN401 - as the provider returned it
    """The value ``row`` carries for the stored field ``spec``, read where the
    field registry says the row holds it; None when the record does not carry it.
    A KeyError for a field no row part holds (an edge or a derived field)."""
    if spec.store in (Store.RECORD, Store.PARENT):
        return row.get(spec.row_name)
    section = ROW_SECTIONS.get(spec.store)
    if section is None or spec.row_name is None:
        raise KeyError(spec.name)
    return (row.get(section) or {}).get(spec.row_name)


def field_value(row: Row, name: str) -> Any:  # noqa: ANN401 - a field is a value, a number, a date or a list
    """A row's value for a declared field; None when the record does not carry
    it. A list field is a list, empty when the record carries none. An attribute
    key reads the row's resolved value (``attributes.resolve_row``)."""
    if is_attribute_key(name):
        return attr.value_of(row, name)
    if name == "deal_outcome":
        deal = row.get("deal") or {}
        if not deal or deal.get("isClosed") is None:
            return None
        return "OPEN" if not deal["isClosed"] else ("WON" if deal.get("isWon") else "LOST")
    if name == "resolution_days":
        resolved, created = stored_value(row, FIELDS["resolved"]), stored_value(row, FIELDS["created"])
        if resolved is None or created is None:
            return None
        return (day_start_ms(_iso(resolved)) - day_start_ms(_iso(created))) // _DAY_MS
    if name == "close_date":
        close = stored_value(row, FIELDS["close_date"])
        try:
            return day_start_ms(str(close)) if close else None
        except ValueError:
            # A connector stored something that is not a date: that is a value the record does not carry.
            return None
    if name == "state_category":
        return state_category(row)
    if name == CONTENT_STATE and (drafted := _mail_content_state(row)) is not None:
        return drafted
    if _mail_field(name) and not answers_mail_fields(stored_value(row, FIELDS["source"])):
        return None
    if name == "subject":
        return subject_or_none(stored_value(row, FIELDS["subject"]))
    if name in _COMPOSED_MAIL:
        return _COMPOSED_MAIL[name](row.get(ROW_SECTIONS[Store.MAIL]) or {}) if _of_types(FIELDS[name], row) else None
    spec = INTERNAL_FIELDS.get(name) or FIELDS.get(name)
    if spec is None:
        raise KeyError(name)
    if spec.store in (Store.RECORD, Store.CHANNEL, Store.MESSAGE) and not _of_types(spec, row):
        # The record node holds the property for other types too (a mail's mimeType), a Slack attachment's root
        # group is its channel, so its row carries the channel part, and a mail with an attached file would take
        # has_file's fallback below: the field applies to none of them.
        return None
    if name == PINNED:
        return pinned_value(row.get(ROW_SECTIONS[Store.MESSAGE]), row.get(ROW_SECTIONS[Store.CHANNEL]))
    if name == SIZE_BYTES:
        return _file_size(row, spec)
    if name == IS_FOLDER:
        # Only a FILE record's own file node says it: a file part another record's row carries is not its own.
        return _is_folder(row) if _of_types(spec, row) else None
    if name == "extension" and _folder(row):
        # OneDrive stores an extension for a folder whose name has a dot (``Plans.pdf``); a folder has none.
        return None
    if _reads_pull_request(row, spec):
        value = _pull_request_value(row, spec)
    else:
        value = _page_value(row) if _reads_page(row, spec) else stored_value(row, spec)
    if spec.flag:
        if value is None and name == "has_file" and row.get(ATTACHED_FILE_ROW_KEY) is True:
            # Saved before the flag existed, with a file stored as its attachment. No such file says nothing.
            return "TRUE"
        return {True: "TRUE", False: "FALSE"}.get(value) if isinstance(value, bool) else None
    if name in _LOWER_CASED and isinstance(value, str):
        # One form per value, so a group never splits pdf, PDF and .pdf.
        value = value.strip().lower()
        value = value.removeprefix(".") if name == "extension" else value
    if _told_unknown(spec, value) or _older_form(spec, row):
        return None
    if spec.multi:
        return None if value is None else [str(v) for v in value if v not in (None, "")]
    if spec.blank_is_missing:
        return value or None
    return value


def _mail_field(name: str | None) -> bool:
    spec = FIELDS.get(name or "")
    return spec is not None and spec.store is Store.MAIL


def _recipients(mail: Mapping[str, Any]) -> list[str] | None:
    """To and Cc together; not known unless both lists are stored (a writer that could not read one leaves it out)."""
    lists = [mail.get(p) for p in MAIL_RECIPIENT_PROPERTIES]
    if not all(isinstance(v, list) for v in lists):
        return None
    return list(dict.fromkeys(str(v) for part in lists for v in part if v))


def _has_attachment(mail: Mapping[str, Any]) -> str | None:
    value = mail.get("hasAttachments")
    return None if not isinstance(value, bool) else ("TRUE" if value else "FALSE")


# Mail fields read from more than one stored property, or not as stored.
_COMPOSED_MAIL = {
    "recipient_address": _recipients,
    "has_attachment": _has_attachment,
    "thread": lambda mail: thread_key(mail.get("mailboxId"), mail.get("threadId")),
}


def _mail_content_state(row: Row) -> str | None:
    """A mail's content state from its own draft flag, where the record stores none: a draft, else current. None for
    any other record, a mail whose connector answers no mail field, or one whose draft flag is not stored."""
    if stored_value(row, FIELDS[CONTENT_STATE]) or stored_value(row, FIELDS["record_type"]) not in MAIL_TYPES:
        return None
    if not answers_mail_fields(stored_value(row, FIELDS["source"])):
        return None
    drafted = (row.get(ROW_SECTIONS[Store.MAIL]) or {}).get("isDraft")
    if not isinstance(drafted, bool):
        return None
    return ContentState.DRAFT.value if drafted else ContentState.CURRENT.value


def _cut(row: Row) -> bool:
    """Whether the mail's stored recipients may lack one it has (``recipients_may_be_missing``)."""
    return recipients_may_be_missing(row.get(ROW_SECTIONS[Store.MAIL]) or {})


def _mail_in(cond: FieldCondition, value: Any) -> bool:  # noqa: ANN401 - a value or a list, as field_value read it
    """Whether a mail field's value is one asked: compared whole in the stored form, case kept (a thread id is the
    source's own), as the providers compare it."""
    wanted = set(cond.in_ or ())
    return bool(wanted & set(value)) if isinstance(value, list) else value in wanted


SIZE_BYTES = "size_bytes"
PINNED = "pinned"
IS_FOLDER = "is_folder"
_LOWER_CASED = frozenset({"extension", "mime_type"})


def _told_unknown(spec: RecordField, value: object) -> bool:
    """Whether ``value`` is a placeholder a writer stores for "the source did not tell"."""
    return bool(spec.unknown_values) and isinstance(value, str) and value.strip().lower() in _lowered(spec.unknown_values)


def _older_form(spec: RecordField, row: Row) -> bool:
    """Whether ``row`` holds, for ``spec``, a form an older build of its connector stored for no value: not known."""
    return spec.name in OLDER_NO_VALUE_FORMS and _of_types(spec, row) and older_no_value_form(
        spec.name, stored_value(row, FIELDS["source"]), stored_value(row, spec))


def _lowered(values: tuple[str, ...]) -> frozenset[str]:
    return frozenset(v.lower() for v in values)


def _folder(row: Row) -> bool:
    return (row.get(ROW_SECTIONS[Store.FILE]) or {}).get("isFile") is False


def _is_folder(row: Row) -> str | None:
    """TRUE for a folder, FALSE for a file, from the file node's isFile; anything but a boolean stored is not known."""
    stored = (row.get(ROW_SECTIONS[Store.FILE]) or {}).get("isFile")
    if not isinstance(stored, bool):
        return None
    return "FALSE" if stored else "TRUE"


def _file_size(row: Row, spec: RecordField) -> Any:  # noqa: ANN401 - a number as the provider returned it
    """A file's size: none for a folder (whose stored size is a writer's 0, not a size), and the file node's own for a
    file written before the record carried its size. A stored 0 is none too: many writers store 0 when the source gave
    no size (Google Drive, Notion, SharePoint, Outlook attachments), so it says nothing of an empty file."""
    if _folder(row):
        return None
    value = stored_value(row, spec)
    if not value:
        value = (row.get(ROW_SECTIONS[Store.FILE]) or {}).get(spec.row_name)
    return value or None


# Whether the record has a file record stored as its attachment, read with the row.
ATTACHED_FILE_ROW_KEY = "attachedFile"


def _iso(epoch_ms: int) -> str:
    return utc_day(epoch_ms) or "N/A"


def keyword_case(kind: FieldKind | None) -> Case:
    """How a field's values settle case before they are compared; the record index builds its keywords by the same
    rule, so a filter counts alike on both paths. A catalog attribute (no field kind) keeps its case: option ids and
    account ids are case-sensitive."""
    if kind is None:
        return Case.PRESERVE
    return Case.LOWER if kind is FieldKind.TEXT else Case.UPPER


@dataclass
class Verdict:
    """True, False or None (unknown), and the fields that made it unknown. ``absent``: a miss only because the record
    carries no value for these fields, said apart so an answer can name them. ``included``: a match only because a
    negated condition met a record with no value for these fields, said so the answer can name them too. ``never_carried``:
    a miss, with or without a negation, because records of this type never carry these fields (``settle``)."""

    value: bool | None
    unknown_fields: frozenset[str] = frozenset()
    absent: frozenset[str] = frozenset()
    included: frozenset[str] = frozenset()
    never_carried: frozenset[str] = frozenset()


# Before a field's name in ``Verdict.unknown_fields``: the record's type never carries it. It has to be among them, or a
# negation or any_of would read the record as decided and match it. Only ``settle`` reads the mark, and takes it off.
_NEVER_CARRIED = "never_carried:"


def _outside_attribute(row: Row, name: object) -> bool:
    """Whether ``name`` is an attribute key ``row`` is outside of (``attr.NOT_APPLICABLE``: another connector's, or outside
    the key's floor, scope or contexts; or a row resolved without the key): neither a value of it, nor missing it, nor
    unknown, wherever the key is read. An undecided key is unknown, so it is not outside."""
    return is_attribute_key(name) and not attr.applies(row, str(name))


def _attribute(cond: FieldCondition, row: Row) -> Verdict:
    """A condition on an attribute key. A record the key does not apply to (``attr.NOT_APPLICABLE``: another
    connector's, or one outside the key's floor, scope or contexts) is left out, negated or not; an applicable record
    without a value is ``missing`` and a miss for any value or range; an unknown one is neither."""
    key = cond.field
    if attr.not_applicable(row, key):
        # A record the key does not apply to (another connector's, or outside the key's floor, scope or contexts): out of
        # the condition, negated or not, and counted as such (``settle``), like a field its type never carries.
        return Verdict(None, frozenset({_NEVER_CARRIED + key}))
    if attr.is_unknown(row, key):
        return Verdict(None, frozenset({key}))
    if _outside_attribute(row, key):
        # A row resolved without the key's binding names it nowhere: out of the condition too, since a plain miss would
        # turn into a match under a ``not``.
        return Verdict(None, frozenset({_NEVER_CARRIED + key}))
    value = attr.value_of(row, key)
    if cond.missing is not None:
        return Verdict((value is None) is cond.missing)
    if value is None or value == []:
        # An applicable record known to hold no value is a miss for that reason alone, which a negation reports; a
        # record of another connector is outside the key and lacks nothing.
        return Verdict(False, absent=frozenset({key}) if attr.applies(row, key) else frozenset())
    if cond.in_ is not None and cond.refs is not None:
        held = keyword_set(value, Case.PRESERVE)
        if held & cond.refs.matches:
            return Verdict(True)
        # An account no person is known for may be the one asked about: unknown, never a miss.
        if cond.refs.unknown is None or held & cond.refs.unknown:
            return Verdict(None, frozenset({key}))
        return Verdict(False)
    if cond.in_ is not None:
        wanted = keyword_set(cond.in_, Case.PRESERVE)
        return Verdict(bool(keyword_set(value, Case.PRESERVE) & wanted))
    if isinstance(value, (list, bool)) or not isinstance(value, (int, float)):
        return Verdict(False)
    if isinstance(cond.from_, str) or isinstance(cond.to, str):
        low, high = cond.bounds_ms(calendar=attr.is_calendar(row, key))
    else:
        low = float(cond.from_) if cond.from_ is not None else None
        high = float(cond.to) if cond.to is not None else None
    return Verdict((low is None or value >= low) and (high is None or value <= high))


def _calendar_date(value: object) -> bool:
    """A date stored as a UTC midnight: a calendar date (a due date) from a source that keeps no time for it."""
    return isinstance(value, int | float) and not isinstance(value, bool) and value % _DAY_MS == 0


def _field(cond: FieldCondition, row: Row) -> Verdict:
    if cond.attribute:
        return _attribute(cond, row)
    if cond.missing is not None:
        return _missing(cond, row)
    if cond.field == "container":
        # Only ever top level (RecordQuery checks), where the provider applies it
        # with nested groups included; a row knows only its own group.
        return Verdict(True)
    value = field_value(row, cond.field)
    spec = field_spec(cond.field)
    if value is None:
        if carries(cond.field, row) is Carries.NEVER:
            return Verdict(None, frozenset({_NEVER_CARRIED + cond.field}))
        if _not_written(spec, row):
            return Verdict(None, frozenset({cond.field}))
        # Sync writes these fields: a record that holds none has no value, so no value or range can match it.
        return Verdict(False, absent=frozenset({cond.field}))
    if cond.in_ is not None and cond.field == POSTING_APP:
        return _posting_app(cond, row, value)
    if cond.in_ is not None and cond.field in MAIL_EXACT_FIELDS:
        if _mail_in(cond, value):
            return Verdict(True)
        if cond.field in MAIL_CUT_LISTS and _cut(row):
            return Verdict(None, frozenset({cond.field}))
        return Verdict(False, absent=frozenset() if value else frozenset({cond.field}))
    if cond.in_ is not None:
        case = keyword_case(spec.kind)
        wanted = keyword_set(cond.in_, case)
        if isinstance(value, list):
            # Any stored value wanted; a record that carries none is a miss, not unknown, and lacks the field.
            return Verdict(bool(keyword_set(value, case) & wanted), absent=frozenset() if value else frozenset({cond.field}))
        return Verdict(canonical_keyword(value, case) in wanted)
    if spec.kind is FieldKind.DATE:
        low, high = cond.bounds_ms(calendar=spec.calendar_dates and _calendar_date(value))
    else:
        low = float(cond.from_) if cond.from_ is not None else None
        high = float(cond.to) if cond.to is not None else None
    return Verdict((low is None or value >= low) and (high is None or value <= high))


POSTING_APP = "posting_app"
# The label of a posting app that gave no name.
UNNAMED_APP = "unnamed app"
# Before an app's stored key in its group value. A wanted value in that form matches by key alone and any other by name
# alone: an app may be named like another app's key, and a group value passed back must select that one app.
APP_KEY_PREFIX = "app:"


def _app_names(row: Row) -> list[str]:
    names = (row.get(ROW_SECTIONS[Store.MESSAGE]) or {}).get(POSTING_APP_NAMES_ROW_KEY)
    return [n if isinstance(n, str) else "" for n in names] if isinstance(names, list) else []


def _folded(name: object) -> str:
    return name.strip().casefold() if isinstance(name, str) else ""


def _posting_app(cond: FieldCondition, row: Row, keys: list[str]) -> Verdict:
    """A group value (``APP_KEY_PREFIX`` and a stored key) matches that app whatever it is called now; any other value
    matches an app stored under that name, case and blanks aside."""
    wanted = [str(v) for v in cond.in_ or []]
    by_key = {w.removeprefix(APP_KEY_PREFIX) for w in wanted if w.startswith(APP_KEY_PREFIX)}
    names = {_folded(w) for w in wanted if not w.startswith(APP_KEY_PREFIX)} - {""}
    hit = bool(by_key & set(keys)) or any(_folded(n) in names for n in _app_names(row))
    return Verdict(hit, absent=frozenset() if keys else frozenset({cond.field}))


def _posting_app_keys(row: Row) -> list[tuple[str, str]]:
    keys = field_value(row, POSTING_APP) or []
    names = _app_names(row)
    return [(APP_KEY_PREFIX + key, (names[i].strip() if i < len(names) else "") or UNNAMED_APP)
            for i, key in enumerate(keys)]


def described_values(name: str, row: Row) -> list[tuple[str, str]] | None:
    """The values ``describe`` shows for a field whose group value is not its stored value, each with its label, in
    the form a condition on the field takes back; None for the other fields, whose stored value is that form."""
    return _posting_app_keys(row) if name == POSTING_APP else None


def _one_label_per_app(members: dict[tuple[str, str], list[Row]]) -> dict[tuple[str, str], list[Row]]:
    """One group per app key across a rename, labelled with the name on its newest record."""
    rows_by_key: dict[str, list[Row]] = defaultdict(list)
    held: dict[str, set[int]] = defaultdict(set)
    for (key, _), rows_in in members.items():
        for row in rows_in:
            if id(row) not in held[key]:
                held[key].add(id(row))
                rows_by_key[key].append(row)
    out: dict[tuple[str, str], list[Row]] = {}
    for key, rows_in in rows_by_key.items():
        newest = max(rows_in, key=lambda r: r.get("updatedAt") or 0)
        out[(key, dict(_posting_app_keys(newest)).get(key, UNNAMED_APP))] = rows_in
    return out


def _missing(cond: FieldCondition, row: Row) -> Verdict:
    """Never unknown for most fields: carrying no value (or carrying one) is the fact asked about. A field that can be
    not known is unknown either way where its value is not known (``_value_not_known``), and a record outside its types
    neither lacks nor carries it (a mail has no file size to lack)."""
    value = field_value(row, cond.field)
    spec = field_spec(cond.field)
    if _may_be_unknown(spec) and not _of_types(spec, row):
        return Verdict(False)
    if _value_not_known(row, cond.field, value):
        return Verdict(None, frozenset({cond.field}))
    return Verdict((value in (None, [])) is cond.missing)


def _may_be_unknown(spec: RecordField) -> bool:
    return spec.missing_is_unknown or bool(spec.unknown_values) or spec.store is Store.MAIL


def _value_not_known(row: Row, name: str, value: Any = None) -> bool:  # noqa: ANN401 - the field's value, already read
    """Whether ``row`` holds no value for the field ``name`` that is known to be none, as ``missing`` and a grouping
    by the field both judge it: a field that can be not known (``missing_is_unknown``, ``unknown_values``, a mail field)
    whose value is not known, a mail's content state with no draft flag read, a core field its record's connector is not
    known to store (``_connector_unwritten``), a pull request that may hold one and has not written it
    (``_pull_request_may_hold``), or a page whose labels are read and none are stored (``_reads_page``). A ticket without
    its node still has none: its fields have no such marker."""
    if value is None:
        value = field_value(row, name)
    if value is not None:
        # No recipient stored is not "none" where the stored lists may lack one.
        return (value == [] and name in MAIL_CUT_LISTS and _of_types(FIELDS[name], row) and _cut(row))
    if name == CONTENT_STATE and stored_value(row, FIELDS["record_type"]) in MAIL_TYPES:
        # Every mail is a draft or not at its source; with no draft flag read (``_mail_content_state``) it is not known.
        return True
    spec = field_spec(name)
    if _connector_unwritten(spec, row):
        return True
    if _may_be_unknown(spec) and _of_types(spec, row) and _not_written(spec, row):
        return True
    if _older_form(spec, row):
        return True
    # A page of a connector that stores its labels, with none stored: they were not read.
    return _pull_request_may_hold(row, spec) or _reads_page(row, spec)


def _not_written(spec: RecordField, row: Row) -> bool:
    """Whether a missing value means the field is not known yet rather than empty: the state category (said apart by
    raw status) or a list stored only by newer writers, unless the record's type never carries it, the content state
    (most sources do not state it, so its absence says nothing of archived), a field every record of its types has at
    its source (a file's size and media type; a folder has no size), a field of the type node the record does not have
    yet, a mail field of a record whose connector answers none (``answers_mail_fields``), or one a pull request may hold
    and has not written (``_pull_request_unwritten``). Also a core field of a record whose connector is not known to store
    it (``_connector_unwritten``)."""
    if _connector_unwritten(spec, row):
        return True
    if spec.name == CONTENT_STATE or (spec.missing_is_unknown and _of_types(spec, row) and not _folder(row)):
        return True
    if spec.store is Store.MAIL and _of_types(spec, row) and not answers_mail_fields(stored_value(row, FIELDS["source"])):
        return True
    if spec.unknown_values and _of_types(spec, row) and _told_unknown(spec, stored_value(row, spec)):
        return True
    if _older_form(spec, row):
        return True
    if (carried := carries(spec.name, row)) is not None:
        return carried is not Carries.NEVER
    if _reads_pull_request(row, spec):
        return _pull_request_unwritten(row, spec)
    if spec.record_types is not None and row.get("recordType") not in spec.record_types:
        return False
    node = DERIVED_INPUT_NODE.get(spec.name) if spec.store is Store.DERIVED else _TYPE_NODE.get(spec.store)
    if node is None:
        return False
    return not any(row.get(n) for n in node)


def _connector_unwritten(spec: RecordField, row: Row) -> bool:
    """Whether a record of the field's types may hold a value its row lacks because its connector is not among those
    that store the field (``carried_fields.CORE_FIELD_WRITERS``). Callers ask it of a row that holds no value."""
    return spec.name in CORE_FIELD_WRITERS and _of_types(spec, row) and unwritten_by_connector(
        spec.name, stored_value(row, FIELDS["source"]))


def _of_types(spec: RecordField, row: Row) -> bool:
    return spec.record_types is None or stored_value(row, FIELDS["record_type"]) in spec.record_types


_TYPE_NODE: dict[Store, tuple[str, ...]] = {
    Store.TICKET: ("ticket",), Store.DEAL: ("deal",), Store.PROJECT: ("project",), Store.WORK: ("ticket", "project"),
    Store.MAIL: ("mail",),
    Store.FILE: ("file",),
}
# The type node each derived field is computed from: until it is written the field is not known, and no input is "no value".
DERIVED_INPUT_NODE: dict[str, tuple[str, ...]] = {"resolution_days": ("ticket",), "deal_outcome": ("deal",)}


def _undecided(row: Row) -> Verdict:
    """A row without the classification edge a condition needs: a miss once
    classification succeeded (or does not apply), else unknown."""
    if classification_pending(row):
        return Verdict(None, frozenset({NO_TEXT if never_has_text(row) else NOT_CLASSIFIED}))
    if classification_failed(row):
        return Verdict(None, frozenset({CLASSIFICATION_FAILED}))
    return Verdict(False)


# Entity types reached over edges extraction writes from the text; the recall
# check decides them from the row, as people and organisations.
EDGE_ENTITY_TYPES = frozenset({"person", "organization", "named_entity"})


def evaluate(cond: Condition, row: Row, *, recall: bool = False) -> Verdict:
    """``recall`` is the recall check's reading of a search hit the scan did
    not match (``recall.py``): a missing person or organisation edge is
    unknown there, not a miss, since extraction is what writes most of them;
    a role filled by someone else, or a field holding another value, is still a miss."""
    if isinstance(cond, FieldCondition):
        return _field(cond, row)
    if isinstance(cond, PersonCondition):
        edges = set(ROLE_EDGES[cond.person.role]) if cond.person.role else set(ROLE_OF_EDGE)
        if edges == {COMMENTED_BY}:
            return _commenter(row, set(cond.person.ids or ()), missing=cond.person.missing if cond.asks_missing else None)
        if cond.asks_missing:
            return _role_held(row, edges, str(cond.person.role), missing=bool(cond.person.missing))
        return _person(row, edges, set(cond.person.ids or ()), recall=recall,
                       one_person_role=holds_one_person_in_role(cond.person.role, row.get("recordType"), row.get("connectorName")), nobody_is_known=cond.person.role == ASSIGNEE)
    if isinstance(cond, MentionCondition):
        if cond.record_ids is not None and row.get("_key") in cond.record_ids:
            return Verdict(True)
        return Verdict(None, frozenset({MENTIONS}))
    if isinstance(cond, OrganizationCondition):
        if any(o["id"] in cond.organization.ids for o in row.get("organizations") or []):
            return Verdict(True)
        if recall:
            return Verdict(None, frozenset({"organization"}))
        # Classification writes the MENTIONS edges; before it runs, no link is no answer.
        return _undecided(row)
    if isinstance(cond, LinkCondition):
        relation = cond.linked_to.relation
        return Verdict(any(
            link["id"] in cond.linked_to.ids and (relation is None or link.get("relation") == relation)
            for link in row.get("links") or []
        ))
    if isinstance(cond, EntityCondition):
        if recall and cond.entity.type in EDGE_ENTITY_TYPES:
            if cond.entity.type == "person":
                return _person(row, set(ROLE_OF_EDGE), {cond.entity.id}, recall=True, one_person_role=False)
            if any(o["id"] == cond.entity.id for o in row.get("organizations") or []):
                return Verdict(True)
            return Verdict(None, frozenset({cond.entity.type}))
        # Only ever top level (RecordQuery checks), where the provider applies it.
        # Edges to a classified entity exist only once classification has run, so
        # the provider also passes rows not classified yet and names, in
        # "entities", the classified entities a row does link to.
        if cond.entity.type not in CLASSIFIED_ENTITY_TYPES or "entities" not in row:
            return Verdict(True)
        if any(e["type"] == cond.entity.type and e["id"] == cond.entity.id for e in row["entities"]):
            return Verdict(True)
        return _undecided(row)
    if isinstance(cond, ExtensionCondition):
        # Only ever top level. Strict: a walk counts only the records it
        # reached through records the user can open, never a guess.
        resolved = cond.resolution
        if resolved is None or resolved.matches_nothing:
            return Verdict(False)
        if resolved.walk is not None and row.get("_key") not in (cond.walk_members or ()):
            return Verdict(False)
        return evaluate_all(list(resolved.conditions), row, recall=recall)
    if isinstance(cond, Not):
        inner = evaluate(cond.not_, row, recall=recall)
        return Verdict(None if inner.value is None else not inner.value, inner.unknown_fields, included=inner.absent)
    parts = [evaluate(c, row, recall=recall) for c in (cond.all_of if isinstance(cond, AllOf) else cond.any_of)]
    return _combined(parts, all_of=isinstance(cond, AllOf), top=False)


def _combined(parts: list[Verdict], *, all_of: bool, top: bool) -> Verdict:
    """An ``all_of``'s or ``any_of``'s verdict from its parts'. ``top``: the query's own conditions, which must all hold;
    a nested ``all_of`` with a part on a key the record is outside of is outside itself, whatever its other parts say,
    so no ``not`` above it turns a false sibling into a match. At the top a failed condition stays a plain miss and
    ``settle`` reads the outside part."""
    if not all_of:
        parts = _without_branches_outside_their_keys(parts)
    elif not top and (outside := [p for p in parts if _outside_mark(p)]):
        return Verdict(None, frozenset().union(*(p.unknown_fields for p in outside)))
    unknown = frozenset().union(*(p.unknown_fields for p in parts if p.value is None))
    decisive = not all_of
    if any(p.value is decisive for p in parts):
        misses = [p for p in parts if p.value is False]
        # Named as lacking only when nothing but missing values ruled the record out.
        absent = frozenset().union(*(p.absent for p in misses)) if not decisive and all(p.absent for p in misses) else frozenset()
        hits = [p for p in parts if p.value is True]
        # Named as included only when every branch that matched did so on a missing value.
        included = frozenset().union(*(p.included for p in hits)) if decisive and all(p.included for p in hits) else frozenset()
        return Verdict(decisive, absent=absent, included=included)
    outside = [p for p in parts if _outside_mark(p)]
    if not decisive and outside:
        # The query's own conditions with none failed: a part on a key the record is outside of cannot hold, so the
        # record is outside, not unknown for the other parts (``settle``).
        return Verdict(None, frozenset().union(*(p.unknown_fields for p in outside)))
    if unknown:
        return Verdict(None, unknown)
    if decisive:
        return Verdict(False, absent=frozenset().union(*(p.absent for p in parts)) if all(p.absent for p in parts) else frozenset())
    return Verdict(True, included=frozenset().union(*(p.included for p in parts)))


def _without_branches_outside_their_keys(parts: list[Verdict]) -> list[Verdict]:
    """An ``any_of``'s branches without those whose attribute keys all do not apply to the record, while another branch
    does apply: such a branch is no branch of the record's, so ``not(any_of(a, b))`` over two scopes' keys judges each
    scope's records by their own branch alone, what it lacks and matches on included. With no branch applying the
    record stays outside. An ``all_of`` keeps them: a condition on a key the record is outside of cannot hold, as the
    store's prune reads it."""
    outside = [_outside_mark(p) for p in parts]
    if not any(outside) or all(outside):
        return parts
    return [p for p, out in zip(parts, outside, strict=True) if not out]


def _outside_mark(verdict: Verdict) -> bool:
    """A verdict left open only because the record is outside the attribute keys it reads (``_outside_attribute``)."""
    return verdict.value is None and bool(verdict.unknown_fields) and all(_outside_key(f) for f in verdict.unknown_fields)


def _outside_key(name: str) -> bool:
    """An attribute key the record is outside of, as ``_attribute`` marks it; a core field its type never carries is not."""
    return name.startswith(_NEVER_CARRIED) and is_attribute_key(name.removeprefix(_NEVER_CARRIED))


# Set on a recall row: the exact ``RECORD_TYPE:EDGE_TYPE`` pairs its connector's
# records carry (``role_carriers.py``), absent when not known.
ROLE_CARRIERS = "roleCarriers"
# Set by the engine before it drops a row's people (a request whose policy shows none): the person-role edge types
# the record has, so "nobody holds the role" is still decided without naming anyone.
ROLES_HELD = "rolesHeld"


COMMENTED_BY = EntityRelations.COMMENTED_BY.value
AUTHORED_BY = EntityRelations.AUTHORED_BY.value
# The unknown reason of a record whose commenters were not all read: the role's own name, as for any role not written.
COMMENTER = "commenter"


def _commenter(row: Row, ids: set[str], *, missing: bool | None) -> Verdict:
    """The commenter role, in scan and recall alike. A missing edge decides only on a record of a type its connector
    declares as carrying comments, and only once the record's count says every commenter read is linked: a count not
    written, or other than the record's edges, leaves it unknown. A type the connector declares without comments never has a
    commenter; a connector that declares nothing leaves every record unknown. The role carriers never decide it: a
    connector that does not write commenters yet would otherwise read as nobody commenting."""
    edges = row.get(COMMENTER_EDGES_ROW_KEY)
    linked = [p for p in row.get("people") or [] if p["role"] == COMMENTED_BY]
    if missing is None and any(p["id"] in ids for p in linked):
        return Verdict(True)
    if missing is not None and (linked or edges):
        return Verdict(not missing)
    types = comment_record_types(row.get("connectorName"))
    if types is None:
        return Verdict(None, frozenset({COMMENTER}))
    if row.get("recordType") not in types:
        return Verdict(bool(missing))
    count = row.get(COMMENTER_COUNT_FIELD)
    # A count below the edges is stale (the edges committed, the count write after them did not): unknown too.
    if not isinstance(count, int) or isinstance(count, bool) or not isinstance(edges, int) or count != edges:
        if missing is not None and isinstance(count, int) and not isinstance(count, bool) and count > 0:
            # Someone commented, linked or not.
            return Verdict(not missing)
        return Verdict(None, frozenset({COMMENTER}))
    return Verdict(bool(missing))


def _commenters_all_linked(row: Row) -> bool:
    """Whether every commenter of ``row`` is known to have an edge: a type its connector declares without comments, or a
    count equal to the record's edges. Someone having commented says nothing of whether the rest are linked."""
    types = comment_record_types(row.get("connectorName"))
    if types is None:
        return False
    if row.get("recordType") not in types:
        return True
    count, edges = row.get(COMMENTER_COUNT_FIELD), row.get(COMMENTER_EDGES_ROW_KEY)
    return isinstance(count, int) and not isinstance(count, bool) and isinstance(edges, int) and count == edges


# Sync links whoever a source names in this role, member or not, so nobody linked is nobody assigned, but only where the
# record's own node says so too: a person without a known email, or one that could not be written, gets no edge.
ASSIGNEE = "assignee"
ASSIGNED_TO = EntityRelations.ASSIGNED_TO.value
ASSIGNEE_STATED_ROW_KEY = "assigneeStated"


def _person(
    row: Row, edges: set[str], ids: set[str], *, recall: bool, one_person_role: bool, nobody_is_known: bool = False,
) -> Verdict:
    in_role = [p for p in row.get("people") or [] if p["role"] in edges]
    if any(p["id"] in ids for p in in_role):
        return Verdict(True)
    # Someone else in a role that holds one person contradicts it; in a role that holds several, or with no
    # role asked, someone else says nothing about an edge of this person that was missed. Two people in a
    # one-person role (edges written before the writer held it to one) break that contract: no contradiction.
    if not recall or (one_person_role and len({p["id"] for p in in_role}) == 1):
        return Verdict(False)
    carried = row.get(ROLE_CARRIERS)
    if carried is not None and not any(f"{row.get('recordType')}:{edge}" in carried for edge in edges):
        # No record of this type from this connector ever has the role: a missed edge is impossible.
        return Verdict(False)
    if nobody_is_known and carried is not None and not in_role and row.get(ASSIGNEE_STATED_ROW_KEY) is False:
        # Its connector writes the role for this type, and neither an edge nor the record's node names anyone.
        return Verdict(False)
    return Verdict(None, frozenset({"person"}))


def partly_written(row: Row, edges: Iterable[str]) -> bool:
    """Whether ``row``'s connector names someone in one of ``edges`` on some records of its type only
    (``PARTIAL_ROLE_WRITERS``): no edge there says the source did not tell, not that nobody holds the role."""
    connector, kind = row.get("connectorName"), row.get("recordType")
    return any((connector, kind, e) in _PARTIAL for e in edges)


_PARTIAL = frozenset((connector, kind, edge.value) for connector, kind, edge in PARTIAL_ROLE_WRITERS)


def edge_may_be_untold(row: Row, edges: Iterable[str]) -> bool:
    """Whether no edge of ``edges`` on ``row`` never says that nobody holds the role, whatever roles its connector turns
    out to write: a chat record's writer can lack one (``writers_may_lack_edges``), and a source may tell a role on some
    records only (``partly_written``)."""
    return writers_may_lack_edges(edges, row.get("recordType"), row.get("connectorName")) or partly_written(row, edges)


def _roles_linked(row: Row) -> set[str]:
    held = row.get(ROLES_HELD)
    return {p["role"] for p in row.get("people") or []} if held is None else set(held)


def _assignee_not_linked(row: Row, edges: set[str]) -> bool:
    """Whether ``edges`` asks for the assignee and the record's own node names one that nothing links."""
    return ASSIGNED_TO in edges and bool(row.get(ASSIGNEE_STATED_ROW_KEY)) and ASSIGNED_TO not in _roles_linked(row)


def _role_held(row: Row, edges: set[str], role: str, *, missing: bool) -> Verdict:
    """Whether anyone holds ``role`` on ``row``. Nobody is a fact only on a record whose connector writes the role
    for its record type (``ROLE_CARRIERS``) and for every record of it (``partly_written``), or whose own node says that
    it has no assignee where the source tells of every one (``states_assignees``); on any other record, or one whose
    connector's set is not known yet, no edge says nothing, so the record is unknown, never a match. An assignee the
    node names holds the role, linked or not."""
    if edges & _roles_linked(row) or _assignee_not_linked(row, edges):
        return Verdict(not missing)
    if (edges == {ASSIGNED_TO} and row.get(ASSIGNEE_STATED_ROW_KEY) is False
            and states_assignees(row.get("connectorName"), row.get("recordType"))):
        return Verdict(missing)
    if edge_may_be_untold(row, edges):
        # A writer can lack an edge (an app, a user of another organization, one whose person node failed to write), and
        # a connector may tell a role on some records only: no edge here is not "nobody".
        return Verdict(None, frozenset({role}))
    carried = row.get(ROLE_CARRIERS)
    if carried is None or not any(f"{row.get('recordType')}:{edge}" in carried for edge in edges):
        return Verdict(None, frozenset({role}))
    return Verdict(missing)


def evaluate_all(conditions: list[Condition], row: Row, *, recall: bool = False) -> Verdict:
    if not conditions:
        return Verdict(True)
    return _combined([evaluate(c, row, recall=recall) for c in conditions], all_of=True, top=True)


def _joined(conditions: Iterable[Condition]) -> Iterator[Condition]:
    """The conditions that must all hold for a match, those of a top-level all_of or an extension each on its own."""
    for cond in conditions:
        if isinstance(cond, AllOf):
            yield from _joined(cond.all_of)
        elif isinstance(cond, ExtensionCondition) and cond.resolution is not None:
            yield from _joined(cond.resolution.conditions)
        else:
            yield cond


# Past this many undecided keys in one verdict, a record stays unknown rather than being judged under every reading.
_MAX_UNDECIDED_READINGS = 4


def settle(conditions: list[Condition], row: Row, *, recall: bool = False) -> Verdict:
    """What ``conditions`` say of ``row`` once a field its type never carries is settled (``_settle_carried``), and once
    an attribute key whose contexts cannot say whether it applies (``attr.UNDECIDED``) is judged under both readings:
    the record holds no value of it either way, so where lacking it and the key not applying give the same answer
    (``in``, a range or ``missing: false``: a miss both ways) that answer is exact, and only where they differ
    (``missing: true``, a negation) does the record stay unknown. A store's attribute prune drops such a record for the
    same reason, so the scan and the evaluator agree, past ``_MAX_UNDECIDED_READINGS`` keys too (``_either``). Up to
    that many keys every joint reading is tried: a key named twice is read the same way in both places, which
    ``_either``'s one pass cannot tell."""
    verdict = _settle_carried(conditions, row, recall=recall)
    # Every undecided key the conditions name, not only those the verdict is open for: a definite part (a false
    # sibling in an all_of) may hide one whose readings would change the answer under a negation.
    named = _attribute_keys(conditions)
    keys = [k for k in attr.undecided(row) if k in named]
    if not keys:
        return verdict
    if len(keys) <= _MAX_UNDECIDED_READINGS:
        values = {r.value for r in _readings(conditions, row, keys, recall=recall)}
        if values in ({False}, {True}):
            (value,) = values
            return verdict if verdict.value is value else Verdict(value)
        return verdict if verdict.value is None else Verdict(None, frozenset(keys))
    # Too many keys to read every way at once. Read each undecided key both ways at once instead, in one pass over the
    # conditions (``_either``): an answer it gives holds under every reading. It finds every miss the prune drops a
    # record for (a condition that must hold, or an any_of of them, missing under both readings of its own keys).
    either = _either(conditions, row, frozenset(keys), recall=recall)
    if either is not None:
        return verdict if verdict.value is either else Verdict(either)
    return verdict if verdict.value is None else Verdict(None, frozenset(keys))


# What a condition can come to over the readings of the undecided keys: a match, a miss, outside the keys it reads
# (``_outside_mark``), or unknown for another reason.
_T, _F, _OUT, _UNK = "match", "miss", "outside", "unknown"


def _either(conditions: list[Condition], row: Row, keys: frozenset[str], *, recall: bool) -> bool | None:
    """``conditions``' answer where every reading of the undecided ``keys`` gives the same one, else None. Each key
    is read both ways wherever it is named, independently, so the outcomes found are a superset of the joint
    readings': a single answer is exact, and where each key is named once the superset is exact too. Linear in the
    size of the conditions."""
    outcomes = _fold_all([_outcomes(c, row, keys, recall=recall) for c in conditions], top=True)
    # At the top a part outside its keys leaves the record out (``settle``), so outside and a miss are one answer;
    # unknown for another reason decides nothing.
    answers = {{_T: True, _F: False, _OUT: False}.get(o) for o in outcomes}
    return answers.pop() if len(answers) == 1 and None not in answers else None


def _kind(verdict: Verdict) -> str:
    if verdict.value is not None:
        return _T if verdict.value else _F
    return _OUT if _outside_mark(verdict) else _UNK


def _outcomes(cond: Condition, row: Row, keys: frozenset[str], *, recall: bool) -> set[str]:
    if isinstance(cond, Not):
        flip = {_T: _F, _F: _T}
        return {flip.get(o, o) for o in _outcomes(cond.not_, row, keys, recall=recall)}
    if isinstance(cond, AllOf):
        return _fold_all([_outcomes(c, row, keys, recall=recall) for c in cond.all_of], top=False)
    if isinstance(cond, AnyOf):
        return _fold_any([_outcomes(c, row, keys, recall=recall) for c in cond.any_of])
    named = _attribute_keys([cond]) & keys
    if not named:
        return {_kind(evaluate(cond, row, recall=recall))}
    if isinstance(cond, FieldCondition):
        # One key: lacking it (held with no value) or not applying.
        return {_kind(evaluate(cond, attr.read_as(row, named, ()), recall=recall)),
                _kind(evaluate(cond, attr.read_as(row, (), named), recall=recall))}
    return {_UNK}


def _fold_all(parts: list[set[str]], *, top: bool) -> set[str]:
    """An all_of's outcomes from its parts' (``_combined``): nested, a part outside its keys makes it outside whatever
    the others are; at the top a failed condition is a plain miss first."""
    rank = [_F, _OUT, _UNK, _T] if top else [_OUT, _F, _UNK, _T]
    out = {_T}
    for part in parts:
        out = {min(a, b, key=rank.index) for a in out for b in part}
    return out


def _fold_any(parts: list[set[str]]) -> set[str]:
    """An any_of's outcomes from its branches' (``_combined``): a branch outside its keys is no branch while another
    applies, and the any_of is outside only when every branch is."""
    def pair(a: str, b: str) -> str:
        if a == _OUT or b == _OUT:
            return b if a == _OUT else a
        return _T if _T in (a, b) else _UNK if _UNK in (a, b) else _F
    out = {_OUT}
    for part in parts:
        out = {pair(a, b) for a in out for b in part}
    return out


def _attribute_keys(conditions: Iterable[Condition]) -> set[str]:
    """The attribute keys ``conditions`` name, at any depth."""
    out: set[str] = set()
    for cond in conditions:
        if isinstance(cond, FieldCondition) and is_attribute_key(cond.field):
            out.add(cond.field)
        elif isinstance(cond, (AllOf, AnyOf)):
            out |= _attribute_keys(cond.all_of if isinstance(cond, AllOf) else cond.any_of)
        elif isinstance(cond, Not):
            out |= _attribute_keys([cond.not_])
        elif isinstance(cond, ExtensionCondition) and cond.resolution is not None:
            out |= _attribute_keys(cond.resolution.conditions)
    return out

def _readings(conditions: list[Condition], row: Row, keys: list[str], *, recall: bool) -> list[Verdict]:
    """``conditions`` settled under every reading of the undecided ``keys``: each key lacked or not applying."""
    return [_settle_carried(conditions, attr.read_as(row, [k for i, k in enumerate(keys) if mask >> i & 1],
                                                     [k for i, k in enumerate(keys) if not mask >> i & 1]),
                            recall=recall) for mask in range(1 << len(keys))]


def _settle_carried(conditions: list[Condition], row: Row, *, recall: bool = False) -> Verdict:
    """What ``conditions`` say of ``row`` once a field its type never carries is settled: unknown for that reason alone in
    one of the conditions that must all hold, it cannot match, whatever the others turn out to be. Below those a not
    may still turn a miss into a match, so there it stays unknown, for the reasons that can change."""
    verdict = evaluate_all(conditions, row, recall=recall)
    marked = {name for name in verdict.unknown_fields if name.startswith(_NEVER_CARRIED)}
    if verdict.value is not None or not marked:
        return verdict
    parts = (evaluate(c, row, recall=recall) for c in _joined(conditions))
    settled = [p.unknown_fields for p in parts if p.value is None and p.unknown_fields <= marked]
    if settled:
        return Verdict(False, never_carried=frozenset(name.removeprefix(_NEVER_CARRIED) for name in frozenset().union(*settled)))
    return Verdict(None, verdict.unknown_fields - marked)


@dataclass
class Tally:
    """What a scan of admitted rows found, before paging."""

    matched: list[Row] = field(default_factory=list)
    unknown: Counter[str] = field(default_factory=Counter)
    # How many rows ``unknown`` speaks of: one that two conditions could not judge is in it twice.
    unjudged: int = 0
    # Rows ruled out only because they hold no value for these fields: misses, counted to be named.
    lacking: Counter[str] = field(default_factory=Counter)
    # Rows ruled out because records of their type never carry these fields, with or without a negation.
    never_carried: Counter[str] = field(default_factory=Counter)
    # Matches counted only because a negated condition met a record with no value for these fields.
    included: Counter[str] = field(default_factory=Counter)
    # The record types of the rows counted in ``matched``, ``lacking`` and ``included`` (``RecordQueryResult.kinds``).
    kinds: dict[tuple[str, str], Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    # Rows left unknown only because they are not classified yet, newest first.
    not_classified: list[Row] = field(default_factory=list)
    # Records a state category condition could not judge, by their raw status: a
    # status that maps to no state category, never guessed into one.
    no_state_category: Counter[str] = field(default_factory=Counter)
    # Every row a figure here speaks of: the matches, those left out for a value they lack and the undecided ones. One
    # that just doesn't match is in none, and nothing tells of it.
    told: set[str] = field(default_factory=set)


def record_type(row: Row) -> str:
    return str(row.get("recordType") or "record")


def tally(query: RecordQuery, rows: Iterable[Row], *, keep_not_classified: int = 0) -> Tally:
    """A row that stands for several records (``folded.AskedRow``) is judged once, and counts for each of them: it is that
    many times among ``matched``."""
    out = Tally()
    for row in rows:
        verdict, times = settle(query.where, row), getattr(row, "times", 1)

        def count(names: Iterable[str], into: Counter[str], times: int = times) -> None:
            for name in names:
                into[name] += times

        if (verdict.value is not False or verdict.absent or verdict.never_carried) and not hasattr(row, "times"):
            out.told.add(str(row["_key"]))
        if verdict.value is True:
            out.matched.extend([row] * times)
            count(verdict.included, out.included)
            for counted in (("total", ""), *(("included", name) for name in verdict.included)):
                out.kinds[counted][record_type(row)] += times
        elif verdict.value is False:
            count(verdict.absent, out.lacking)
            for name in verdict.absent:
                out.kinds["lacking", name][record_type(row)] += times
            count(verdict.never_carried, out.never_carried)
        elif verdict.value is None:
            count(verdict.unknown_fields, out.unknown)
            out.unjudged += times
            if STATE_CATEGORY in verdict.unknown_fields and is_work_item(row):
                out.no_state_category[raw_status(row)] += times
            if NOT_CLASSIFIED in verdict.unknown_fields and len(out.not_classified) < keep_not_classified:
                out.not_classified.append(row)
    return out


class AggregateValue(NamedTuple):
    """An aggregate over some rows. ``missing``: rows that hold no value of its field. ``unknown``: rows whose value
    is not known (an attribute read before the record last changed, one the source could not give whole, or a key whose
    values are still being read). Any may hold a value that is not in ``value``, so ``value`` is not exact while any
    is."""

    value: float | None
    missing: int = 0
    unknown: int = 0


def aggregate_value(query: RecordQuery, rows: list[Row]) -> AggregateValue:
    op = query.aggregate.op
    if op == "count":
        return AggregateValue(float(len(rows)))
    if op not in BUILTIN_AGGREGATES:
        # An added aggregate is the extension's value (``extension_value``), not one number here.
        return AggregateValue(None)
    name = str(query.aggregate.field)
    # A record outside an attribute key neither holds a value of it nor lacks one: it is in neither count.
    rows = [r for r in rows if not _outside_attribute(r, name)]
    read = [r for r in rows if not _aggregate_unknown(name, r)]
    known = [float(v) for v in (field_value(r, name) for r in read) if v is not None]
    missing, unknown = len(read) - len(known), len(rows) - len(read)
    if not known:
        return AggregateValue(None, missing, unknown)
    result = {"sum": sum(known), "min": min(known), "max": max(known), "avg": sum(known) / len(known)}[op]
    return AggregateValue(result, missing, unknown)


def _aggregate_unknown(name: str, row: Row) -> bool:
    """Whether ``row``'s value of the aggregate's field is not known: an attribute's, a field that can be not known
    (a file whose source gave no size), or one a pull request may hold and has not written (a closed one's resolved
    date), judged as conditions and groupings judge it. Any other field without a value holds none."""
    if is_attribute_key(name):
        return attr.is_unknown(row, name)
    return _value_not_known(row, name)


def _group_label(value: object) -> str:
    """A boolean as ``in`` compares it (``true``), so a group's label used as a filter value matches its records."""
    return (canonical_keyword(value) or "") if isinstance(value, bool) else value if isinstance(value, str) else str(value)


# Before the key of a line that is no value, so no value's own key equals it: a ticket may be labelled "none". No source
# writes this control character, and unlike \x1c to \x1f ``str.strip`` leaves it on, so a trimmed key still tells them
# apart. A value that begins with it all the same, after any blanks, has it once more in its key.
_NOT_A_VALUE = "\x01"
WITHOUT_VALUE = f"{_NOT_A_VALUE}none"
NOT_KEPT = f"{_NOT_A_VALUE}not_kept"
VALUE_UNKNOWN = f"{_NOT_A_VALUE}unknown"


def _key_and_label(value: object) -> tuple[str, str]:
    label = _group_label(value)
    return (_NOT_A_VALUE + label if label.lstrip().startswith(_NOT_A_VALUE) else label), label


def _group_keys(query: RecordQuery, row: Row) -> list[tuple[str, str]]:
    by = query.group_by
    assert by is not None
    if by.field == POSTING_APP:
        return _posting_app_keys(row)
    if by.field is not None:
        value = field_value(row, by.field)
        if isinstance(value, list):
            return [_key_and_label(v) for v in value]
        return [] if value is None else [_key_and_label(value)]
    if by.month is not None:
        value = field_value(row, by.month)
        if value is None:
            return []
        # A date no calendar shows has no place in time: among the latest months the row reads as carrying no date.
        month = utc_month(value) or (None if query.latest_months else _iso(value))
        return [] if month is None else [(month,) * 2]
    if by.organization:
        return [(o["id"], o.get("name") or o["id"]) for o in row.get("organizations") or []]
    return [(person_key(p.get("email"), p["id"], str(p.get("collection") or "")), "")
            for p in _people_in_role(by.person_role, row)]


def _role_edges(role: str | None) -> set[str]:
    return set(ROLE_EDGES[role]) if role else set(ROLE_OF_EDGE)


def _people_in_role(role: str | None, row: Row) -> list[dict[str, Any]]:
    edges = _role_edges(role)
    return [p for p in row.get("people") or [] if p["role"] in edges]


def groups(
    query: RecordQuery, rows: list[Row], *, app_names: Mapping[str, str] | None = None, viewer: Viewer | None = None,
) -> list[Group]:
    """Top groups by count; a row with two people in the role counts for both,
    and a row with two values of a list field (two labels) under each.
    People group by person (``person_identity``), not by node: the key is
    one of their ids, the label ``labels_for`` over the groups shown, the
    apps that tell namesakes apart read from ``app_names`` and the group's own
    (admitted) rows."""
    return bounded_groups(query, rows, app_names=app_names, viewer=viewer).shown


class BoundedGroups(NamedTuple):
    shown: list[Group]
    # Groups known to exist beyond ``shown``; a lower bound when ``capped``.
    beyond: int = 0
    capped: bool = False


def bounded_groups(
    query: RecordQuery, rows: list[Row], *, key_cap: int = policy.MAX_GROUP_KEYS,
    app_names: Mapping[str, str] | None = None, viewer: Viewer | None = None,
) -> BoundedGroups:
    """``groups``, holding at most ``key_cap`` distinct keys: a key first met past the cap is not held (its rows
    fall to the other group), and ``capped`` says so, since the groups shown are then among those held.
    A query that keeps its latest months shows those, in order of time, instead of the top by count."""
    by = query.group_by
    if by is None:
        return BoundedGroups([])
    members: dict[tuple[str, str], list[Row]] = defaultdict(list)
    held: set[object] = set()
    capped = False
    # A posting app is one group under each name it went by: the cap counts its key, so a rename loses no row.
    per_app = by.field == POSTING_APP
    for row in rows:
        for key in dict.fromkeys(_group_keys(query, row)):
            ident = key[0] if per_app else key
            if ident not in held and len(held) >= key_cap:
                capped = True
                continue
            held.add(ident)
            members[key].append(row)
    if by.field == POSTING_APP:
        members = _one_label_per_app(members)
    # A key met past the cap is at least one more group.
    beyond = max(0, len(members) - query.top) + capped
    if not (by.by_person or by.person_role is not None):
        ranked = (sorted(members.items())[-query.top:] if query.latest_months
                  else sorted(members.items(), key=lambda kv: (-len(kv[1]), kv[0][1]))[: query.top])
        return BoundedGroups([_group(query, key, label, rows_in) for (key, label), rows_in in ranked], beyond, capped)
    people = {
        p.key: p for p in group_people(
            {"id": n["id"], "collection": n.get("collection"), "name": n.get("name"), "email": n.get("email")}
            for row in rows for n in _people_in_role(by.person_role, row)
        )
    }
    viewer = viewer or Viewer.of_install()
    # Ranked by count, then by the plain label and id; namesakes are told apart only among the groups shown.
    shown = sorted(members.items(), key=lambda kv: (
        -len(kv[1]), label_for(people[kv[0][0]], viewer), people[kv[0][0]].ids[0]))[: query.top]
    apps = {key: [(app_names or {}).get(str(r.get("connectorId") or ""), "") for r in rows_in]
            for (key, _), rows_in in shown}
    labels = labels_for([people[key] for (key, _), _ in shown], viewer, apps=apps)
    return BoundedGroups([_group(query, people[key].ids[0], label, rows_in)
                          for ((key, _), rows_in), label in zip(shown, labels, strict=True)], beyond, capped)


def other_group(query: RecordQuery, rows: list[Row], shown: list[Group]) -> Group | None:
    """The matched rows in no shown group that carry a value: with the shown groups and the rows that carry none,
    a single-valued breakdown then adds up to the total. A row of a multi-valued field with any value shown is not
    here."""
    keys = {g.key for g in shown}
    rest = [r for r in rows if (found := [k for k, _ in _group_keys(query, r)]) and not keys & set(found)]
    return _group(query, OTHER, policy.OTHER_GROUP, rest) if rest else None


def may_be_in_another_group(query: RecordQuery, row: Row) -> bool:
    """Whether ``row`` may belong to a group nothing says yet: its value is not known, as a condition on it would be
    unknown (nobody in a role too, unless that is known; a chat record's authors unless its ``authorsPartial`` is false),
    its assignee is named and not linked, classification, which links
    records to organisations, has not succeeded, or the request may not see people and companies. A parent the user
    cannot open is not said here: it reads as none."""
    by = query.group_by
    if by is None:
        return False
    if by.organization:
        return "organizations" not in row or classification_pending(row) or classification_failed(row)
    if by.by_person or by.person_role is not None:
        edges = _role_edges(by.person_role)
        if edges == {COMMENTED_BY}:
            return "people" not in row or not _commenters_all_linked(row)
        if "people" not in row or _assignee_not_linked(row, edges):
            return True
        if writers_may_lack_edges(edges, row.get("recordType"), row.get("connectorName")):
            # A chat record's writers are linked only where each resolves to a person: its own mark says whether one of
            # this org's was left without an edge (absent, stored before the mark, reads as true). The row is already
            # the asker's, so no probe. A false mark puts the record in exactly its authors' groups, none for an app's;
            # by person in no role, another role's edges still decide as on any record.
            if row.get(AUTHORS_PARTIAL_FIELD) is not False:
                return True
            if edges == {AUTHORED_BY}:
                return False
        return _role_held(row, edges, "person", missing=False).value is None
    name = by.field or by.month
    if name is None:
        return False
    if is_attribute_key(name):
        return attr.is_unknown(row, name)
    spec = field_spec(name)
    if name in MAIL_CUT_LISTS and _of_types(FIELDS[name], row) and _cut(row):
        # A recipient the stored lists do not hold may be a group of its own.
        return True
    return field_value(row, name) is None and _not_written(spec, row)


OTHER = "other"


# Matched rows grouped by commenter whose commenters are not all read: they may belong to any group.
COMMENTERS_UNREAD_LABEL = "unknown (commenters not read)"


# Rows grouped by organisation that fall in no organisation, by why. Never
# merged into a real group: an unclassified record may yet name one.
NO_ORGANIZATION = "no_organization"
# Rows a field, month or person grouping puts in no group: the record does not carry it.
NO_VALUE = "no_value"
# Of a grouping by person, those whose own node names an assignee that nothing links.
NAMED_ONLY = "named_only"
UNASSIGNED_LABELS = {
    NO_ORGANIZATION: "(no organization)",
    NOT_CLASSIFIED: "unknown (not classified yet)",
    CLASSIFICATION_FAILED: "unknown (classification failed)",
    NO_TEXT: "unknown (no text to classify)",
}


def without_group(query: RecordQuery, rows: list[Row]) -> dict[str, list[Row]]:
    """The rows a field, month or person grouping puts in no group, by why: ``NO_VALUE``; grouped by assignee
    ``NAMED_ONLY``, told apart as the condition tells them ("nobody is assigned" does not match one whose node names
    somebody); and also ``VALUE_UNKNOWN``: by a person role, those that may be in another group (commenters not all
    read, a chat record with no author edge); by a field, those whose value is not known (an attribute not read yet or
    not read whole, a field that can be not known, ``_value_not_known``), which may hold any; by an attribute key,
    ``NOT_KEPT``: records outside the key, which hold it neither with nor without a value. Empty for a grouping that
    tells its reasons itself."""
    by = query.group_by
    if by is None or by.organization or by.field == STATE_CATEGORY or by.field in LIST_FIELDS:
        return {}
    edges = _role_edges(by.person_role) if by.by_person or by.person_role is not None else set()
    name = by.field or by.month
    out: dict[str, list[Row]] = {NO_VALUE: [], NAMED_ONLY: [], VALUE_UNKNOWN: [], NOT_KEPT: []}
    for row in rows:
        if not _group_keys(query, row):
            if _outside_attribute(row, by.field):
                out[NOT_KEPT].append(row)
                continue
            # A record whose value is not known (a chat record with no author edge, commenters not all read) is not one
            # that has none, so "(no X)" is never shown as exact for it.
            unknown = (attr.is_unknown(row, str(by.field)) if is_attribute_key(by.field)
                       else by.person_role is not None and may_be_in_another_group(query, row)
                       or name is not None and _value_not_known(row, name))
            out[NAMED_ONLY if _assignee_not_linked(row, edges) else VALUE_UNKNOWN if unknown else NO_VALUE].append(row)
    return {why: lacking for why, lacking in out.items() if lacking}


def unassigned(query: RecordQuery, rows: list[Row]) -> list[Group]:
    """Matched rows a grouping puts in no group, by why, so the groups, the
    other group and these add up. By organisation (classification-derived): those not
    classified yet, those whose classification failed, and those classified
    with no organisation. By state category: each record whose status maps to no
    state category, under that raw status. By state category or a list field: records
    that carry none, those of a type we keep none for (a file), and those not known
    to (unknown). By another field, a month or people in a role: those that do
    not carry it, and apart from them those whose value is not known."""
    by = query.group_by
    if by is None:
        return []
    if by.field == STATE_CATEGORY:
        return _without_state_category(query, rows)
    if by.field in LIST_FIELDS:
        return _without_values(query, by.field, rows)
    if not by.organization:
        name = by.field or by.month or by.person_role or "person"
        label = (policy.NO_READABLE_PARENT if by.field and not is_attribute_key(by.field)
                 and field_spec(by.field).store is Store.PARENT else f"(no {name})")
        # A mail field is stored and not answered (a Gmail record, a row without its mail part): not read, not absent.
        unread = (f"unknown ({name} not read)" if is_attribute_key(by.field) or _mail_field(by.field)
                  else COMMENTERS_UNREAD_LABEL if by.person_role is not None and _role_edges(by.person_role) == {COMMENTED_BY}
                  else f"unknown ({name} not known)" if by.person_role is not None else f"unknown ({name} not stored)")
        labels = {NO_VALUE: label, NAMED_ONLY: "(assignee named, not linked)", VALUE_UNKNOWN: unread,
                  NOT_KEPT: f"({name} does not apply)"}
        return [_group(query, why, labels[why], lacking) for why, lacking in without_group(query, rows).items()]
    members: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        if row.get("organizations"):
            continue
        reason = (NO_TEXT if classification_pending(row) and never_has_text(row)
                  else NOT_CLASSIFIED if classification_pending(row)
                  else CLASSIFICATION_FAILED if classification_failed(row) else NO_ORGANIZATION)
        members[reason].append(row)
    return [_group(query, reason, UNASSIGNED_LABELS[reason], members[reason])
            for reason in UNASSIGNED_LABELS if members.get(reason)]


def _group(query: RecordQuery, key: str, label: str, rows: list[Row]) -> Group:
    op = query.aggregate.op
    added = registry().aggregates.get(op)
    if added is not None:
        return Group(key=key, label=label, count=len(rows), extension_value=added.compute(query, rows, grouped=True))
    if op == "count":
        return Group(key=key, label=label, count=len(rows))
    found = aggregate_value(query, rows)
    return Group(key=key, label=label, count=len(rows), value=found.value, value_unknown=found.unknown)


# The unassigned key of a record whose status maps to no state category, before its raw status.
NO_STATE_CATEGORY = "no_state_category"


def _without_state_category(query: RecordQuery, rows: list[Row]) -> list[Group]:
    members: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        if is_work_item(row) and state_category(row) is None:
            members[raw_status(row)].append(row)
    ranked = sorted(members.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    return [_group(query, f"{NO_STATE_CATEGORY}:{status}", f"no state category: status '{status}'", rows_in)
            for status, rows_in in ranked] + _without_values(query, STATE_CATEGORY, [r for r in rows if not is_work_item(r)])


def _without_values(query: RecordQuery, name: str, rows: list[Row]) -> list[Group]:
    none, not_kept, unknown = [], [], []
    for row in rows:
        if not field_value(row, name):
            (unknown if may_be_in_another_group(query, row)
             else not_kept if carries(name, row) is Carries.NEVER else none).append(row)
    why = "not stored or not read" if any(carries(name, row) is Carries.UNDECIDED for row in unknown) else "not stored"
    lines = ((WITHOUT_VALUE, f"(no {name})", none), (NOT_KEPT, f"(no {name} kept)", not_kept),
             (VALUE_UNKNOWN, f"unknown ({name} {why})", unknown))
    return [_group(query, key, label, rows_in) for key, label, rows_in in lines if rows_in]


__all__ = ["ROLES_HELD", "ROLE_CARRIERS", "OTHER", "bounded_groups", "may_be_in_another_group", "other_group", "EDGE_ENTITY_TYPES", "CLASSIFICATION_FAILED", "NO_TEXT", "MENTIONS", "NO_STATE_CATEGORY", "NO_STATUS", "STATE_CATEGORY",
           "is_work_item", "raw_status", "state_category", "NOT_CLASSIFIED", "NO_ORGANIZATION", "NOT_KEPT", "NO_VALUE", "VALUE_UNKNOWN", "WITHOUT_VALUE", "UNASSIGNED_LABELS", "unassigned", "ROLE_OF_EDGE", "Row", "Tally", "Verdict", "AggregateValue", "aggregate_value", "evaluate", "evaluate_all",
           "field_value", "groups", "reads_page", "reads_pull_request", "record_type", "settle", "stored_value", "tally", "without_group"]
