"""HubSpot CRM objects as PipesHub records: their text, their links, and which are the creator's.

The connector is personal: it syncs the records of the HubSpot user whose email is the
PipesHub creator's, and only the creator reads them (records inherit up to the App).
A HubSpot token reads the whole account whoever installed it, so the connector picks the
records itself: those the user owns or that are shared with them or one of their teams.
HubSpot's per-object "All / Team" view setting is not in its API, so it is not applied;
that errs towards hiding. A Super Admin sees everything, files included.

Products have no owner and every HubSpot user picks them when adding line items, so every
user gets them. A deal's line items are part of the deal's text.
"""

import hashlib
import mimetypes
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.config.constants.arangodb import (
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
    RecordRelations,
)
from app.connectors.utils.record_ids import new_record_id
from app.models.entities import (
    CommentRecord,
    DealRecord,
    FileRecord,
    MailRecord,
    MeetingRecord,
    Priority,
    ProductRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    RelatedExternalRecord,
    Status,
    TicketRecord,
    WebpageRecord,
)
from app.utils.html_markdown import html_to_markdown

FILES_GROUP_ID = "files"
# ponytail: a record's text names its first 25 linked contacts and companies; more is noise.
MAX_LINKED = 25

ACCESS_PROPERTIES = (
    "hubspot_owner_id",
    "hs_shared_user_ids",
    "hs_shared_team_ids",
)
LINKED_PROPERTIES = {
    "contacts": ("firstname", "lastname", "email", "jobtitle", "phone"),
    "companies": ("name", "domain", "industry", "city"),
    "deals": ("dealname",),
    "tickets": ("subject",),
    "line_items": ("name", "quantity", "price", "amount", "hs_sku"),
}
# ponytail: a note has no title in HubSpot; its first words stand in, cut here.
TITLE_CHARS = 80


@dataclass(frozen=True)
class ObjectSpec:
    name: str
    type_id: str
    label: str
    group_name: str
    record_type: RecordType
    group_type: RecordGroupType
    title_property: str
    properties: tuple[str, ...]
    links_to: tuple[str, ...]
    # HubSpot refuses to page deleted meetings (HTTP 400 "not yet supported for object type
    # 0-47"); their deletions wait for a full sync's cleanup.
    lists_archived: bool = True
    # False for objects without an owner (products): every user gets them.
    owned: bool = True
    # Contacts keep it in "lastmodifieddate"; searching them on hs_lastmodifieddate matches nothing.
    modified_property: str = "hs_lastmodifieddate"

    @property
    def all_properties(self) -> list[str]:
        return list(dict.fromkeys(self.properties + ACCESS_PROPERTIES + (self.modified_property,)))


DEALS = ObjectSpec(
    "deals", "0-3", "Deal", "Deals", RecordType.DEAL, RecordGroupType.DEAL, "dealname",
    ("dealname", "amount", "dealstage", "pipeline", "closedate", "description", "dealtype",
     "hs_priority", "hs_is_closed", "hs_is_closed_won", "createdate"),
    ("companies", "contacts", "line_items"),
)
TICKETS = ObjectSpec(
    "tickets", "0-5", "Ticket", "Tickets", RecordType.TICKET, RecordGroupType.CASE, "subject",
    ("subject", "content", "hs_pipeline", "hs_pipeline_stage", "hs_ticket_priority",
     "hs_ticket_category", "createdate", "closed_date"),
    ("companies", "contacts", "deals"),
)
TASKS = ObjectSpec(
    "tasks", "0-27", "Task", "Tasks", RecordType.TASK, RecordGroupType.TASK, "hs_task_subject",
    ("hs_task_subject", "hs_task_body", "hs_task_status", "hs_task_priority", "hs_task_type",
     "hs_timestamp", "hs_createdate"),
    ("companies", "contacts", "deals", "tickets"),
)
MEETINGS = ObjectSpec(
    "meetings", "0-47", "Meeting", "Meetings", RecordType.MEETING, RecordGroupType.TASK, "hs_meeting_title",
    ("hs_meeting_title", "hs_meeting_body", "hs_meeting_start_time", "hs_meeting_end_time",
     "hs_meeting_outcome", "hs_meeting_location", "hs_createdate"),
    ("companies", "contacts", "deals", "tickets"),
    lists_archived=False,
)
_ACTIVITY_LINKS = ("companies", "contacts", "deals", "tickets")
NOTES = ObjectSpec(
    "notes", "0-46", "Note", "Notes", RecordType.COMMENT, RecordGroupType.TASK, "hs_note_body",
    ("hs_note_body", "hs_timestamp", "hs_createdate"),
    _ACTIVITY_LINKS,
)
CALLS = ObjectSpec(
    "calls", "0-48", "Call", "Calls", RecordType.MEETING, RecordGroupType.TASK, "hs_call_title",
    ("hs_call_title", "hs_call_body", "hs_call_direction", "hs_call_disposition", "hs_call_duration",
     "hs_call_status", "hs_call_recording_url", "hs_call_from_number", "hs_call_to_number",
     "hs_timestamp", "hs_createdate"),
    _ACTIVITY_LINKS,
)
EMAILS = ObjectSpec(
    "emails", "0-49", "Email", "Emails", RecordType.MAIL, RecordGroupType.MAILBOX, "hs_email_subject",
    ("hs_email_subject", "hs_email_text", "hs_email_html", "hs_email_direction", "hs_email_status",
     "hs_email_from_email", "hs_email_to_email", "hs_email_cc_email", "hs_email_bcc_email",
     "hs_timestamp", "hs_createdate"),
    _ACTIVITY_LINKS,
)
CONTACTS = ObjectSpec(
    "contacts", "0-1", "Contact", "Contacts", RecordType.WEBPAGE, RecordGroupType.WEB, "email",
    ("firstname", "lastname", "email", "phone", "mobilephone", "jobtitle", "company", "lifecyclestage",
     "hs_lead_status", "city", "state", "country", "createdate"),
    ("companies", "deals", "tickets"),
    modified_property="lastmodifieddate",
)
COMPANIES = ObjectSpec(
    "companies", "0-2", "Company", "Companies", RecordType.WEBPAGE, RecordGroupType.WEB, "name",
    ("name", "domain", "industry", "phone", "city", "state", "country", "numberofemployees",
     "annualrevenue", "lifecyclestage", "description", "createdate"),
    ("contacts", "deals", "tickets"),
)
PRODUCTS = ObjectSpec(
    "products", "0-7", "Product", "Products", RecordType.PRODUCT, RecordGroupType.PRODUCT, "name",
    ("name", "description", "price", "hs_sku", "hs_product_type", "hs_recurring_billing_period", "createdate"),
    (),
    owned=False,
)
OBJECT_SPECS = (DEALS, TICKETS, TASKS, MEETINGS, NOTES, CALLS, EMAILS, CONTACTS, COMPANIES, PRODUCTS)
SPECS_BY_NAME = {spec.name: spec for spec in OBJECT_SPECS}
SPECS_BY_TYPE_ID = {spec.type_id: spec for spec in OBJECT_SPECS}
RECORD_TYPE_OF = {spec.name: spec.record_type for spec in OBJECT_SPECS if spec.name in ("deals", "tickets", "contacts", "companies")}

_TICKET_PRIORITY = {"LOW": Priority.LOW, "MEDIUM": Priority.MEDIUM, "HIGH": Priority.HIGH, "URGENT": Priority.CRITICAL}
_TASK_STATUS = {
    "NOT_STARTED": Status.NEW,
    "IN_PROGRESS": Status.IN_PROGRESS,
    "WAITING": Status.WAITING,
    "DEFERRED": Status.PENDING,
    "COMPLETED": Status.DONE,
}


@dataclass
class Directory:
    """What one sync read about the account: its owners, and the labels records refer to."""

    portal_id: str
    ui_domain: str = "app.hubspot.com"
    # Active owners by owner id: {"user_id", "email", "name"}.
    owners: dict[str, dict[str, str | None]] = field(default_factory=dict)
    # (object type, pipeline id) -> label, and (object type, stage id) -> {"label", "state"}.
    pipelines: dict[tuple[str, str], str] = field(default_factory=dict)
    stages: dict[tuple[str, str], dict[str, str | None]] = field(default_factory=dict)

    def record_url(self, type_id: str, object_id: str) -> str:
        return f"https://{self.ui_domain}/contacts/{self.portal_id}/record/{type_id}/{object_id}"

    def owner_label(self, owner_id: str | None) -> str | None:
        owner = self.owners.get(owner_id or "")
        if not owner:
            return None
        return f"{owner['name']} <{owner['email']}>" if owner.get("name") else owner.get("email")


def external_id(spec: ObjectSpec, object_id: str) -> str:
    # HubSpot ids are unique only within an object type.
    return f"{spec.type_id}:{object_id}"


def split_ids(value: object) -> list[str]:
    return [part for part in str(value or "").split(";") if part.strip()]


def to_ms(value: object) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError:
            return int(value) if str(value).isdigit() else None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


@dataclass(frozen=True)
class Me:
    """The HubSpot user the connector syncs for: the one whose email is the creator's."""

    user_id: str
    owner_id: str | None
    team_ids: frozenset[str]
    super_admin: bool

    def fingerprint(self) -> dict[str, object]:
        return {"user_id": self.user_id, "owner_id": self.owner_id,
                "team_ids": sorted(self.team_ids), "super_admin": self.super_admin}


def sees_all(spec: ObjectSpec, me: Me) -> bool:
    return me.super_admin or not spec.owned


def is_mine(spec: ObjectSpec, props: Mapping[str, object], me: Me) -> bool:
    """Owned by the user, or shared with them or one of their teams."""
    if sees_all(spec, me):
        return True
    if me.owner_id and str(props.get("hubspot_owner_id") or "") == me.owner_id:
        return True
    return me.user_id in split_ids(props.get("hs_shared_user_ids")) or bool(
        me.team_ids.intersection(split_ids(props.get("hs_shared_team_ids"))))


def access_filters(spec: ObjectSpec, me: Me) -> list[dict[str, object]] | None:
    """The CRM search filters, ORed, that find ``is_mine`` records; None when every record is."""
    if sees_all(spec, me):
        return None
    filters: list[dict[str, object]] = [
        {"propertyName": "hs_shared_user_ids", "operator": "IN", "values": [me.user_id]}]
    if me.owner_id:
        filters.append({"propertyName": "hubspot_owner_id", "operator": "IN", "values": [me.owner_id]})
    if me.team_ids:
        filters.append({"propertyName": "hs_shared_team_ids", "operator": "IN", "values": sorted(me.team_ids)})
    return filters


def _line(label: str, value: object) -> str | None:
    return f"**{label}:** {value}" if value not in (None, "") else None


def _linked_lines(object_type: str, linked: list[Mapping[str, object]]) -> list[str]:
    lines = []
    for item in linked[:MAX_LINKED]:
        props = item.get("properties") or {}
        if object_type == "contacts":
            name = " ".join(p for p in (props.get("firstname"), props.get("lastname")) if p) or "(no name)"
            details = ", ".join(str(p) for p in (props.get("email"), props.get("jobtitle"), props.get("phone")) if p)
        elif object_type == "companies":
            name = props.get("name") or props.get("domain") or "(no name)"
            details = ", ".join(str(p) for p in (props.get("domain"), props.get("industry"), props.get("city")) if p)
        elif object_type == "line_items":
            name = props.get("name") or "(no name)"
            details = ", ".join(f"{label} {props[key]}" for key, label in (
                ("quantity", "qty"), ("price", "unit price"), ("amount", "total"), ("hs_sku", "SKU")) if props.get(key))
        else:
            name = props.get("dealname") or props.get("subject") or f"#{item.get('id')}"
            details = ""
        lines.append(f"- {name}" + (f" ({details})" if details else ""))
    return lines


def _body(value: object) -> str:
    text = str(value or "").strip()
    return html_to_markdown(text).strip() if "<" in text else text


def record_title(spec: ObjectSpec, obj: Mapping[str, object]) -> str:
    props = obj.get("properties") or {}
    if spec is CONTACTS:
        title = " ".join(p for p in (props.get("firstname"), props.get("lastname")) if p) or props.get("email")
    elif spec is NOTES:
        first = next((line.strip("#*-> ").strip() for line in _body(props.get("hs_note_body")).splitlines() if line.strip()), "")
        title = first[:TITLE_CHARS] + ("..." if len(first) > TITLE_CHARS else "")
    elif spec is COMPANIES:
        title = props.get("name") or props.get("domain")
    else:
        title = props.get(spec.title_property)
    return str(title or f"{spec.label} {obj.get('id')}")


def _emails(value: object) -> list[str]:
    return [e.strip() for e in str(value or "").replace(",", ";").split(";") if e.strip()]


def render_markdown(
    spec: ObjectSpec,
    obj: Mapping[str, object],
    linked: Mapping[str, list[Mapping[str, object]]],
    directory: Directory,
) -> str:
    """The text indexed for one object. Its hash (title line excluded) is the record's revision, so keep it free of volatile fields."""
    props = obj.get("properties") or {}
    lines = [f"# {record_title(spec, obj)}", "", f"**Type:** HubSpot {spec.label.lower()}"]
    pipeline = props.get("pipeline") or props.get("hs_pipeline")
    stage = props.get("dealstage") or props.get("hs_pipeline_stage")
    fields: list[str | None] = [
        _line("Pipeline", directory.pipelines.get((spec.name, str(pipeline)), pipeline) if pipeline else None),
        _line("Stage", (directory.stages.get((spec.name, str(stage))) or {}).get("label", stage) if stage else None),
        _line("Owner", directory.owner_label(str(props.get("hubspot_owner_id") or ""))),
    ]
    if spec is DEALS:
        fields += [_line("Amount", props.get("amount")), _line("Close date", props.get("closedate")),
                   _line("Deal type", props.get("dealtype")), _line("Priority", props.get("hs_priority"))]
    elif spec is TICKETS:
        fields += [_line("Priority", props.get("hs_ticket_priority")), _line("Category", props.get("hs_ticket_category")),
                   _line("Closed", props.get("closed_date"))]
    elif spec is TASKS:
        fields += [_line("Status", props.get("hs_task_status")), _line("Priority", props.get("hs_task_priority")),
                   _line("Task type", props.get("hs_task_type")), _line("Due", props.get("hs_timestamp"))]
    elif spec is MEETINGS:
        fields += [_line("Starts", props.get("hs_meeting_start_time")), _line("Ends", props.get("hs_meeting_end_time")),
                   _line("Location", props.get("hs_meeting_location")), _line("Outcome", props.get("hs_meeting_outcome"))]
    elif spec is NOTES:
        fields += [_line("Date", props.get("hs_timestamp"))]
    elif spec is CALLS:
        duration = _float(props.get("hs_call_duration"))
        fields += [_line("Date", props.get("hs_timestamp")), _line("Direction", props.get("hs_call_direction")),
                   _line("Status", props.get("hs_call_status")), _line("Outcome", props.get("hs_call_disposition")),
                   _line("Duration", f"{round(duration / 1000)}s" if duration else None),
                   _line("From", props.get("hs_call_from_number")), _line("To", props.get("hs_call_to_number")),
                   _line("Recording", props.get("hs_call_recording_url"))]
    elif spec is EMAILS:
        fields += [_line("Date", props.get("hs_timestamp")), _line("Direction", props.get("hs_email_direction")),
                   _line("Status", props.get("hs_email_status")), _line("From", props.get("hs_email_from_email")),
                   _line("To", ", ".join(_emails(props.get("hs_email_to_email"))) or None),
                   _line("Cc", ", ".join(_emails(props.get("hs_email_cc_email"))) or None)]
    elif spec is CONTACTS:
        place = ", ".join(str(p) for p in (props.get("city"), props.get("state"), props.get("country")) if p)
        fields += [_line("Email", props.get("email")), _line("Phone", props.get("phone") or props.get("mobilephone")),
                   _line("Job title", props.get("jobtitle")), _line("Company", props.get("company")),
                   _line("Lifecycle stage", props.get("lifecyclestage")), _line("Lead status", props.get("hs_lead_status")),
                   _line("Location", place or None)]
    elif spec is COMPANIES:
        place = ", ".join(str(p) for p in (props.get("city"), props.get("state"), props.get("country")) if p)
        fields += [_line("Domain", props.get("domain")), _line("Industry", props.get("industry")),
                   _line("Phone", props.get("phone")), _line("Employees", props.get("numberofemployees")),
                   _line("Annual revenue", props.get("annualrevenue")), _line("Lifecycle stage", props.get("lifecyclestage")),
                   _line("Location", place or None)]
    elif spec is PRODUCTS:
        fields += [_line("Price", props.get("price")), _line("SKU", props.get("hs_sku")),
                   _line("Product type", props.get("hs_product_type")),
                   _line("Billing period", props.get("hs_recurring_billing_period"))]
    lines += [f for f in fields if f]
    body = _body(props.get("description") or props.get("content") or props.get("hs_task_body")
                 or props.get("hs_meeting_body") or props.get("hs_note_body") or props.get("hs_call_body")
                 or props.get("hs_email_text") or props.get("hs_email_html"))
    if body:
        lines += ["", "## Description", "", body]
    for object_type, heading in (("line_items", "Line items"), ("companies", "Companies"), ("contacts", "Contacts"),
                                 ("deals", "Deals"), ("tickets", "Tickets")):
        items = _linked_lines(object_type, list(linked.get(object_type) or []))
        if items:
            lines += ["", f"## {heading}", "", *items]
    return "\n".join(lines) + "\n"


def content_revision(markdown: str) -> str:
    # The "# title" line is not hashed: a rename updates the record without re-indexing it.
    return hashlib.sha256(markdown.partition("\n")[2].encode("utf-8")).hexdigest()


def _float(value: object) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def build_record(
    spec: ObjectSpec,
    obj: Mapping[str, object],
    markdown: str,
    linked_ids: Mapping[str, list[str]],
    directory: Directory,
    connector_id: str,
    *,
    index: bool,
) -> Record:
    props = obj.get("properties") or {}
    object_id = str(obj["id"])
    record_external_id = external_id(spec, object_id)
    owner = directory.owners.get(str(props.get("hubspot_owner_id") or "")) or {}
    common: dict[str, object] = {
        "id": new_record_id(connector_id, record_external_id),
        "record_name": record_title(spec, obj),
        "record_type": spec.record_type,
        "record_group_type": spec.group_type,
        "external_record_id": record_external_id,
        "external_revision_id": content_revision(markdown),
        "external_record_group_id": spec.name,
        "version": 0,
        "origin": OriginTypes.CONNECTOR,
        "connector_name": Connectors.HUBSPOT,
        "connector_id": connector_id,
        "mime_type": MimeTypes.BLOCKS.value,
        "weburl": directory.record_url(spec.type_id, object_id),
        "source_created_at": to_ms(obj.get("created_at")),
        "source_updated_at": to_ms(obj.get("updated_at")),
        # Personal: the record inherits its folder, which inherits the App only the creator passes.
        "inherit_permissions": True,
        "related_external_records": [
            RelatedExternalRecord(
                external_record_id=external_id(SPECS_BY_NAME[object_type], linked_id),
                record_type=record_type,
                relation_type=RecordRelations.LINKED_TO,
            )
            for object_type, record_type in RECORD_TYPE_OF.items()
            if object_type != spec.name
            for linked_id in linked_ids.get(object_type) or []
        ],
    }
    if not index:
        common["indexing_status"] = ProgressStatus.AUTO_INDEX_OFF.value

    if spec is DEALS:
        return DealRecord(
            **common,
            name=props.get("dealname"),
            amount=_float(props.get("amount")),
            expected_close_date=props.get("closedate"),
            type=props.get("dealtype"),
            owner_id=owner.get("user_id"),
            is_won=str(props.get("hs_is_closed_won")).lower() == "true" if props.get("hs_is_closed_won") else None,
            is_closed=str(props.get("hs_is_closed")).lower() == "true" if props.get("hs_is_closed") else None,
            created_date=props.get("createdate"),
        )
    if spec is MEETINGS:
        start, end = to_ms(props.get("hs_meeting_start_time")), to_ms(props.get("hs_meeting_end_time"))
        return MeetingRecord(
            **common,
            host_email=owner.get("email"),
            start_time=props.get("hs_meeting_start_time"),
            end_time=props.get("hs_meeting_end_time"),
            duration_minutes=(end - start) // 60_000 if start and end and end >= start else None,
        )
    if spec is CALLS:
        duration = _float(props.get("hs_call_duration"))
        return MeetingRecord(
            **common,
            host_email=owner.get("email"),
            start_time=props.get("hs_timestamp"),
            duration_minutes=int(duration // 60_000) if duration else None,
            recording_url=props.get("hs_call_recording_url"),
        )
    if spec is NOTES:
        return CommentRecord(**common, author_source_id=str(owner.get("user_id") or props.get("hubspot_owner_id") or ""))
    if spec is EMAILS:
        return MailRecord(
            **common,
            subject=props.get("hs_email_subject"),
            from_email=props.get("hs_email_from_email"),
            to_emails=_emails(props.get("hs_email_to_email")),
            cc_emails=_emails(props.get("hs_email_cc_email")),
            bcc_emails=_emails(props.get("hs_email_bcc_email")),
        )
    if spec in (CONTACTS, COMPANIES):
        return WebpageRecord(**common)
    if spec is PRODUCTS:
        return ProductRecord(**common, sku=props.get("hs_sku"), list_price=_float(props.get("price")))
    if spec is TICKETS:
        stage = directory.stages.get((spec.name, str(props.get("hs_pipeline_stage")))) or {}
        state = str(stage.get("state") or "").upper()
        status = Status.CLOSED if state == "CLOSED" else Status.OPEN if state == "OPEN" else None
        priority = _TICKET_PRIORITY.get(str(props.get("hs_ticket_priority") or "").upper())
        source_status = stage.get("label")
    else:
        status = _TASK_STATUS.get(str(props.get("hs_task_status") or "").upper())
        priority = _TICKET_PRIORITY.get(str(props.get("hs_task_priority") or "").upper())
        source_status = props.get("hs_task_status")
    return TicketRecord(
        **common,
        status=status,
        source_status=source_status,
        priority=priority,
        assignee=owner.get("name") or owner.get("email"),
        assignee_email=owner.get("email"),
    )


def build_record_group(spec_name: str, group_name: str, group_type: RecordGroupType, connector_id: str, web_url: str) -> RecordGroup:
    return RecordGroup(
        name=group_name,
        external_group_id=spec_name,
        group_type=group_type,
        connector_name=Connectors.HUBSPOT,
        connector_id=connector_id,
        web_url=web_url,
        inherit_permissions=True,
    )


def build_file_record(file: Mapping[str, object], directory: Directory, connector_id: str, *, index: bool) -> FileRecord:
    file_id = str(file["id"])
    record_external_id = f"file:{file_id}"
    extension = str(file.get("extension") or "").lower() or None
    name = str(file.get("name") or file_id)
    filename = f"{name}.{extension}" if extension and not name.lower().endswith(f".{extension}") else name
    mime, _ = mimetypes.guess_type(filename)
    try:
        mime_type = MimeTypes(mime).value if mime else MimeTypes.BIN.value
    except ValueError:
        mime_type = MimeTypes.BIN.value
    updated = to_ms(file.get("updated_at"))
    record = FileRecord(
        id=new_record_id(connector_id, record_external_id),
        record_name=filename,
        record_type=RecordType.FILE,
        record_group_type=RecordGroupType.FILE_SHARE,
        external_record_id=record_external_id,
        # The content checksum when HubSpot sends one, so a rename does not re-index; else the update time.
        external_revision_id=f"md5:{file['file_md5']}" if file.get("file_md5") else f"updated:{updated or ''}",
        external_record_group_id=FILES_GROUP_ID,
        version=0,
        origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.HUBSPOT,
        connector_id=connector_id,
        mime_type=mime_type,
        weburl=f"https://{directory.ui_domain}/files/{directory.portal_id}/?showDetails={file_id}",
        source_created_at=to_ms(file.get("created_at")),
        source_updated_at=updated,
        size_in_bytes=file.get("size") if isinstance(file.get("size"), int) else None,
        is_file=True,
        extension=extension,
        path=file.get("path") if isinstance(file.get("path"), str) else None,
        inherit_permissions=True,
    )
    if not index:
        record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
    return record

