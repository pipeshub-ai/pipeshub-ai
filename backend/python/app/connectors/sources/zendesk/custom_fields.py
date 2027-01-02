"""Zendesk ticket custom fields as attribute catalog entries and ticket attribute values: the catalog map.

``GET /api/v2/ticket_fields`` lists every ticket field with its immutable id, its type (immutable too), its title and,
for a dropdown or a multi-select, its options. The ticket list call the sync already makes (the incremental ticket
export) returns each ticket's ``custom_fields`` as ``[{"id", "value"}]``, so the values cost no request.

========================  =======================  ===========================================================
Zendesk type              Value kind               Why
========================  =======================  ===========================================================
``tagger`` (dropdown)     ENUM, one                the stored value is the option's tag, its name the label
``multiselect``           ENUM, many               each selected option's tag
``checkbox``              BOOL                     unchecked is false, a value like any other
``integer``, ``decimal``  NUMBER
``date``                  DATE                     a calendar date (``YYYY-MM-DD``)
``text``, ``regexp``      KEYWORD                  one short line, matched as written
``lookup``                KEYWORD, one             the linked user's or organization's name, or the linked
``multi_lookup``          KEYWORD, many            ticket's id; staff-only (``LOOKUP_TARGETS``)
``textarea``              not an attribute         long text belongs to text search
``partialcreditcard``     not an attribute         a card number fragment is never stored as a filter
lookup to a custom        not an attribute         the value is a record id; its name costs a request per
object                                             record
system fields             not an attribute         subject, status, priority and type are the ticket's own
                                                   fields; group and assignee are built-in values below
========================  =======================  ===========================================================

A lookup field's value is the linked object's id ("the id is stored as the lookup field value"; a ``multi_lookup``'s is
an array of ids). A linked user is named from the users the sync already holds (the staff it lists and the users the
ticket pages sideload), an organization from the organizations the pages sideload, and a ticket by its id, which is how
people name a ticket. An id none of those names is stored as unreadable: unknown, never none. Every lookup field is
staff-only whatever ``visible_in_portal`` says: its value names a user or an organization an end user reading the ticket
may not be shown (the organization built-in is staff-only for the same reason), and Zendesk lets a ``multi_lookup`` be
shown in the portal only when it links custom objects.
https://developer.zendesk.com/api-reference/ticketing/lookup_relationships/lookup_relationships/
https://developer.zendesk.com/api-reference/ticketing/tickets/ticket_fields/

Ticket properties kept beside them (``BUILTIN_SPECS``). Zendesk's field list does not hold them, so the connector adds
``BUILTIN_DEFINITIONS`` to every definitions pass; their ids are words, so they never meet a custom field's numeric id.
Who sees each is read from the Requests API, the end-user view of a ticket: it returns ``via`` to end users, and
returns neither tags, brand nor satisfaction rating. It returns ``organization_id`` but not the organization's name, and
a CC from another organization may not read that name, so the organization is staff-only. The ticket form is shown to
end users only "if the form is visible to end users", a per-form rule, so it is staff-only too. ``solved_at`` comes from
the ticket metrics, which Zendesk serves to agents alone. The Requests API returns the assignee and the group only "if
the field is visible to end users", a per-account setting, so both are staff-only; it never returns the followers, who
are agents. It returns the CCs, but a CC's name may be one another reader is not shown, so the CCs are staff-only too.
The agent status is a custom status's agent label, which end users never see (they see ``end_user_label``, the ticket's
stored status). People are kept by name: a person named here is a value to filter on, not a role edge, which every
reader of the ticket would see. A satisfaction rating's comment is the end user's own words and
is never kept: only its score.
https://developer.zendesk.com/api-reference/ticketing/tickets/ticket-requests/
https://developer.zendesk.com/api-reference/ticketing/tickets/ticket_metrics/

The key is ``<connector id>/<field id>``: a rename changes the label, never the key. The title shown to end users
(``title_in_portal``) and the untranslated title are aliases.

Who sees a field: anyone who can open a ticket is either staff (agents and admins) or an end user (the requester, a
CC, a member of the sharing organization). Zendesk shows a field to end users only when ``visible_in_portal`` is true.
Any other field, including one that does not say, is shown to staff alone, so it is RESTRICTED: its values are kept but
never indexed or shown until a grant for the staff audience exists.

A field Zendesk deactivates (``active`` false) keeps its key, marked deprecated, and is shown to staff alone whatever
``visible_in_portal`` says: Zendesk hides a deactivated field from every ticket form, including those of closed and
archived tickets, while its data stays in the ticket audits. Restricting the definition is chosen over not reading its
values because visibility belongs to the definition: values stored before the field was deactivated stay hidden with
it, which skipping new reads would not do, and a reactivated field answers again without a full resync. One Zendesk no
longer lists at all stays in the catalog as deprecated and restricted too (``deprecates_removed``).
https://support.zendesk.com/hc/en-us/articles/4408828883738-Editing-and-managing-your-ticket-fields
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.connectors.core.attributes.kit import AttributeKit
from app.connectors.core.attributes.source import AttributeSource, FieldSpec
from app.connectors.sources.zendesk.declaration import zendesk_declaration
from app.connectors.sources.zendesk.proposed_mappings import PROPOSED_MAPPINGS
from app.modules.attributes.claims import Unreadable
from app.modules.attributes.definition import AttributeType, Cardinality

if TYPE_CHECKING:
    from app.connectors.core.interfaces.connector.declaration import (
        ConnectorDeclaration,
    )

#: Agents and admins: they see every ticket field.
STAFF = "staff"
#: The requester, CCs and members of the sharing organization: they see only the fields shown in the portal.
END_USER = "end_user"

#: Zendesk field type -> (value kind, cardinality). A type not listed is not an attribute.
FIELD_TYPES: dict[str, tuple[AttributeType, Cardinality]] = {
    "tagger": (AttributeType.ENUM, Cardinality.ONE),
    "multiselect": (AttributeType.ENUM, Cardinality.MANY),
    "checkbox": (AttributeType.BOOL, Cardinality.ONE),
    "integer": (AttributeType.NUMBER, Cardinality.ONE),
    "decimal": (AttributeType.NUMBER, Cardinality.ONE),
    "date": (AttributeType.DATE, Cardinality.ONE),
    "text": (AttributeType.KEYWORD, Cardinality.ONE),
    "regexp": (AttributeType.KEYWORD, Cardinality.ONE),
}
#: Lookup field type -> cardinality; their value kind is KEYWORD, resolved from the linked id (``lookup_values``).
LOOKUP_TYPES: dict[str, Cardinality] = {"lookup": Cardinality.ONE, "multi_lookup": Cardinality.MANY}
#: The linked objects a lookup is kept for. A custom object record is named only by a request per record.
LOOKUP_USER, LOOKUP_ORGANIZATION, LOOKUP_TICKET = "zen:user", "zen:organization", "zen:ticket"
LOOKUP_TARGETS = frozenset({LOOKUP_USER, LOOKUP_ORGANIZATION, LOOKUP_TICKET})
#: Types left out on purpose, so a reader of the map sees they were weighed (see the table above).
NOT_ATTRIBUTES = frozenset({"textarea", "partialcreditcard"})


#: Marks a definition the connector adds (``BUILTIN_DEFINITIONS``); no item of Zendesk's field list carries it.
BUILTIN_MARK = "pipeshub_builtin"
#: Where ``builtin_values`` puts a ticket's built-in values for ``record_fields``.
BUILTIN_VALUES = "pipeshub_builtin_values"
#: Where ``lookup_values`` puts a ticket's lookup field values, by field id, for ``record_fields``.
LOOKUP_VALUES = "pipeshub_lookup_values"
SATISFACTION_SCORES = (("offered", "Offered"), ("unoffered", "Unoffered"), ("good", "Good"), ("bad", "Bad"))
_ALL = frozenset({STAFF, END_USER})
_STAFF = frozenset({STAFF})

BUILTIN_SPECS: dict[str, FieldSpec] = {s.field_id: s for s in (
    FieldSpec("via_channel", "Channel", AttributeType.KEYWORD, _ALL, aliases=("Via", "Ticket channel")),
    FieldSpec("organization", "Organization", AttributeType.KEYWORD, _STAFF, aliases=("Requester organization",)),
    FieldSpec("tags", "Tags", AttributeType.KEYWORD, _STAFF, cardinality=Cardinality.MANY, aliases=("Tag",)),
    FieldSpec("brand", "Brand", AttributeType.KEYWORD, _STAFF),
    FieldSpec("ticket_form", "Ticket form", AttributeType.KEYWORD, _STAFF, aliases=("Form",)),
    FieldSpec("satisfaction", "Satisfaction rating", AttributeType.ENUM, _STAFF, aliases=("CSAT", "Satisfaction"),
              enum_values=SATISFACTION_SCORES),
    FieldSpec("solved_at", "Solved date", AttributeType.DATE, _STAFF, aliases=("Solved",)),
    FieldSpec("assignee", "Assignee", AttributeType.KEYWORD, _STAFF, aliases=("Assigned agent", "Assigned to")),
    FieldSpec("group", "Group", AttributeType.KEYWORD, _STAFF, aliases=("Assigned group", "Team")),
    FieldSpec("followers", "Followers", AttributeType.KEYWORD, _STAFF, cardinality=Cardinality.MANY,
              aliases=("Follower",)),
    FieldSpec("ccs", "CCs", AttributeType.KEYWORD, _STAFF, cardinality=Cardinality.MANY, aliases=("CC", "Email CCs")),
    FieldSpec("agent_status", "Agent status", AttributeType.KEYWORD, _STAFF,
              aliases=("Custom status", "Ticket status for agents")),
)}
BUILTIN_DEFINITIONS: tuple[dict[str, Any], ...] = tuple({"id": i, BUILTIN_MARK: True} for i in BUILTIN_SPECS)

#: Zendesk's via ids, for a ``via.channel`` given as a number rather than its type.
#: https://developer.zendesk.com/documentation/ticketing/reference-guides/via-types/
VIA_TYPES: dict[int, str] = {
    0: "web_form", 4: "mail", 5: "web_service", 8: "rule", 9: "linked_problem", 10: "group_deletion",
    11: "user_change", 12: "user_deletion", 13: "group_change", 14: "resource_push", 15: "iphone",
    16: "get_satisfaction", 17: "dropbox", 19: "merge", 20: "batch", 21: "recovered_from_suspended_tickets",
    22: "automatic_solution_suggestions", 23: "twitter_favorite", 24: "topic", 25: "user_merge", 26: "twitter_dm",
    27: "closed_ticket", 28: "logmein_rescue", 29: "chat", 30: "twitter", 31: "ticket_sharing", 32: "macro_reference",
    33: "voicemail", 34: "phone_call_inbound", 35: "phone_call_outbound", 36: "blog", 37: "text_message",
    38: "facebook_post", 39: "import", 40: "github", 41: "facebook_message", 42: "lotus", 43: "monitor_event",
    44: "api_voicemail", 45: "api_phone_call_inbound", 46: "api_phone_call_outbound", 47: "churned_account",
    48: "web_widget", 49: "mobile_sdk", 50: "helpcenter", 51: "sample_ticket", 52: "sample_interactive_ticket",
    53: "admin_setting", 54: "satisfaction_prediction", 55: "any_channel", 56: "mobile", 57: "sms",
    58: "ticket_tagging", 59: "connect_ipm", 60: "connect_mail", 61: "connect_sms", 62: "rule_revision",
    63: "answer_bot_for_agents", 64: "answer_bot_for_slack", 65: "answer_bot_for_sdk", 66: "answer_bot_api",
    67: "answer_bot_for_web_widget", 68: "symphony", 69: "side_conversation", 70: "answer_bot", 71: "omnichannel",
    72: "line", 73: "wechat", 74: "whatsapp", 75: "native_messaging", 76: "mailgun", 77: "messagebird_sms",
    78: "sunshine_conversations_facebook_messenger", 79: "telegram", 80: "twilio_sms", 81: "viber", 82: "google_rcs",
    83: "apple_business_chat", 84: "google_business_messages", 85: "kakaotalk", 86: "instagram_dm",
    87: "sunshine_conversations_api", 88: "sunshine_conversations_twitter_dm", 89: "chat_offline_message",
    90: "chat_transcript", 91: "business_messaging_slack_connect",
}


def _no_name(_raw_id: object) -> str | None:
    return None


@dataclass(frozen=True)
class TicketNames:
    """What names a ticket's ids: organization, brand and form names by id and each ticket's metric set by ticket id
    (the ticket pages sideload them), a user's and a group's name by id (the staff and groups the sync lists, and the
    users the pages sideload), and a custom status's agent label by id."""

    organizations: Mapping[str, str]
    brands: Mapping[str, str]
    forms: Mapping[str, str]
    metric_sets: Mapping[str, Mapping[str, Any]]
    user_name: Callable[[object], str | None] = _no_name
    group_name: Callable[[object], str | None] = _no_name
    # An organization the pages did not sideload, named from the organizations the sync listed.
    organization_name: Callable[[object], str | None] = _no_name
    agent_statuses: Mapping[str, str] = field(default_factory=dict)


def _named(raw_id: object, names: Mapping[str, str]) -> str | None:
    return names.get(str(raw_id)) if raw_id is not None else None


def _organization(raw_id: object, names: TicketNames) -> str | None:
    return _named(raw_id, names.organizations) or (names.organization_name(raw_id) if raw_id is not None else None)


def builtin_values(ticket: Mapping[str, Any], names: TicketNames) -> tuple[dict[str, Any], frozenset[str]]:
    """The ticket's built-in values by field id, and the ids whose value the ticket holds but could not be read: an id
    no sideload named, a channel number Zendesk does not list, a solved ticket with no metric set. Those are stored as
    ``Unreadable.READ_FAILED``, which the claim writer keeps as the unreadable marker, so the ticket reads unknown for
    them, never none. Left out, the current claim would say the ticket holds no value."""
    out: dict[str, Any] = {}
    unread: set[str] = set()
    via = ticket.get("via")
    channel = via.get("channel") if isinstance(via, Mapping) else None
    if isinstance(channel, bool):
        unread.add("via_channel")
    elif isinstance(channel, int):
        if channel in VIA_TYPES:
            out["via_channel"] = VIA_TYPES[channel]
        else:
            unread.add("via_channel")
    elif isinstance(channel, str) and channel.strip():
        out["via_channel"] = channel.strip().lower()
    tags = ticket.get("tags")
    # The Ticket schema gives tags as "An array of tag strings" or "A single tag string".
    if isinstance(tags, str):
        tags = [tags]
    if isinstance(tags, list):
        kept = [str(t).strip() for t in tags if isinstance(t, (str, int)) and not isinstance(t, bool) and str(t).strip()]
        if kept:
            out["tags"] = kept
    for field_id, raw_id, table in (("organization", ticket.get("organization_id"), names.organizations),
                                    ("brand", ticket.get("brand_id"), names.brands),
                                    ("ticket_form", ticket.get("ticket_form_id"), names.forms)):
        if raw_id is None:
            continue
        name = _organization(raw_id, names) if field_id == "organization" else _named(raw_id, table)
        if name:
            out[field_id] = name
        else:
            unread.add(field_id)
    rating = ticket.get("satisfaction_rating")
    if rating is not None:
        # Zendesk gives "the satisfaction rating of the ticket, if it exists, or the state of satisfaction, "offered"
        # or "unoffered"": an object with a score, or the state alone as a string. Null on plans without CSAT.
        score = rating.get("score") if isinstance(rating, Mapping) else rating
        score = score.strip().lower() if isinstance(score, str) else None
        if score in dict(SATISFACTION_SCORES):
            out["satisfaction"] = score
        else:
            unread.add("satisfaction")
    metric_set = names.metric_sets.get(str(ticket.get("id")))
    if metric_set is None:
        unread.add("solved_at")
    elif metric_set.get("solved_at"):
        out["solved_at"] = metric_set["solved_at"]
    for field_id, raw_id, name_of in (("assignee", ticket.get("assignee_id"), names.user_name),
                                      ("group", ticket.get("group_id"), names.group_name)):
        if raw_id is None:
            continue
        name = name_of(raw_id)
        if name:
            out[field_id] = name
        else:
            unread.add(field_id)
    ccs = ticket.get("email_cc_ids")
    # ``collaborator_ids`` is what an account without CCs and followers enabled holds.
    for field_id, ids in (("followers", ticket.get("follower_ids")),
                          ("ccs", ccs if ccs is not None else ticket.get("collaborator_ids"))):
        people = _names(ids, names.user_name)
        if people is None:
            unread.add(field_id)
        elif people:
            out[field_id] = people
    status_id = ticket.get("custom_status_id")
    if status_id is not None:
        label = names.agent_statuses.get(str(status_id))
        if label:
            out["agent_status"] = label
        else:
            unread.add("agent_status")
    out.update(dict.fromkeys(unread, Unreadable.READ_FAILED))
    return out, frozenset(unread)


def _names(ids: object, name_of: Callable[[object], str | None]) -> list[str] | None:
    """The names of ``ids`` in order, once each; None when one of them has no name, so the value reads unknown rather
    than as a shorter list."""
    if ids is None:
        return []
    if not isinstance(ids, list):
        return None
    out: dict[str, None] = {}
    for raw_id in ids:
        if raw_id is None or isinstance(raw_id, bool):
            continue
        name = name_of(raw_id)
        if not name:
            return None
        out[name] = None
    return list(out)


def lookup_values(ticket: Mapping[str, Any], targets: Mapping[str, str],
                  names: TicketNames) -> tuple[dict[str, Any], bool]:
    """The ticket's lookup field values by field id, for the fields in ``targets`` (field id -> linked object type),
    and whether some linked id could not be named. An unnamed one is stored as ``Unreadable.READ_FAILED``, so the
    ticket reads unknown for that field, never none; an unset field is left as Zendesk gives it (null)."""
    out: dict[str, Any] = {}
    unread = False
    for entry in ticket.get("custom_fields") or ():
        if not isinstance(entry, Mapping) or entry.get("id") is None:
            continue
        target = targets.get(str(entry["id"]))
        value = entry.get("value")
        if target is None or value is None or value == [] or value == "":
            continue
        if target == LOOKUP_TICKET:
            def name_of(raw_id: object) -> str | None:
                return str(raw_id).strip() or None
        elif target == LOOKUP_USER:
            name_of = names.user_name
        else:
            def name_of(raw_id: object) -> str | None:
                return _organization(raw_id, names)
        if isinstance(value, list):
            named = _names(value, name_of)
        else:
            one = name_of(value) if not isinstance(value, (bool, dict)) else None
            named = one or None
        if named is None:
            out[str(entry["id"])] = Unreadable.READ_FAILED
            unread = True
        else:
            out[str(entry["id"])] = named
    return out, unread


def _alias(text: object, label: str) -> str | None:
    # A dynamic content placeholder ({{dc.region}}) names a translation, not the field.
    value = str(text or "").strip()
    return value if value and value != label and "{{" not in value else None


def _options(raw: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    out: dict[str, str] = {}
    for option in raw.get("custom_field_options") or ():
        if not isinstance(option, dict):
            continue
        tag = str(option.get("value") or "").strip()
        if tag and tag not in out:
            out[tag] = str(option.get("name") or tag).strip() or tag
    return tuple(out.items())


def _field_order(field_id: str) -> tuple[int, str]:
    """By the numeric id, so a field created later never pushes out one already kept. The built-in ones first: their
    values cost nothing and every ticket has them."""
    if field_id in BUILTIN_SPECS:
        return (-1, field_id)
    return (int(field_id), field_id) if field_id.isdigit() else (2**63, field_id)


class ZendeskAttributeSource(AttributeSource):
    log_name = "zendesk"
    record_audiences = frozenset({STAFF, END_USER})
    proposed_mappings = PROPOSED_MAPPINGS
    deprecates_removed = True

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        if raw.get(BUILTIN_MARK) is True:
            return BUILTIN_SPECS.get(str(raw.get("id") or ""))
        raw_type = str(raw.get("type") or "")
        kind = FIELD_TYPES.get(raw_type)
        lookup = raw_type in LOOKUP_TYPES
        if lookup:
            kind = ((AttributeType.KEYWORD, LOOKUP_TYPES[raw_type])
                    if raw.get("relationship_target_type") in LOOKUP_TARGETS else None)
        field_id = str(raw.get("id") or "")
        label = str(raw.get("title") or raw.get("raw_title") or "").strip()
        if kind is None or not field_id or not label:
            return None
        attr_type, cardinality = kind
        deactivated = raw.get("active") is False
        aliases = tuple(dict.fromkeys(a for a in (_alias(raw.get("title_in_portal"), label),
                                                  _alias(raw.get("raw_title"), label)) if a))
        return FieldSpec(
            field_id=field_id, label=label, type=attr_type, cardinality=cardinality, aliases=aliases,
            # Only an explicit true proves end users see the field; anything else leaves it to staff.
            audiences=(self.record_audiences if raw.get("visible_in_portal") is True and not deactivated and not lookup
                       else frozenset({STAFF})),
            enum_values=_options(raw) if attr_type is AttributeType.ENUM else (),
            deprecated=deactivated,
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        return raw

    def field_order(self, field_id: str) -> tuple[Any, ...]:
        return _field_order(field_id)

    def record_fields(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        out = {str(f.get("id")): f.get("value") for f in record.get("custom_fields") or ()
               if isinstance(f, dict) and f.get("id") is not None}
        for values in (record.get(LOOKUP_VALUES), record.get(BUILTIN_VALUES)):
            if isinstance(values, Mapping):
                out.update(values)
        return out

    def declaration(self) -> ConnectorDeclaration:
        return zendesk_declaration()


SOURCE = ZendeskAttributeSource()


def attribute_kit_for(connector_id: str, connector_name: str) -> AttributeKit:
    return AttributeKit(SOURCE, connector_id, connector_name)
