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
``textarea``              not an attribute         long text belongs to text search
``partialcreditcard``     not an attribute         a card number fragment is never stored as a filter
``lookup``,               not an attribute         a link to a user, an organization or a record: a role or a
``multi_lookup``                                   link, not a value
system fields             not an attribute         subject, status, priority, type, group and assignee are the
                                                   ticket's own fields or deliberately not stored
                                                   (``TICKET_GRANT_MODEL`` in ``connector.py``)
========================  =======================  ===========================================================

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

from typing import TYPE_CHECKING, Any

from app.connectors.core.attributes.kit import AttributeKit
from app.connectors.core.attributes.source import AttributeSource, FieldSpec
from app.connectors.sources.zendesk.declaration import ZENDESK_DECLARATION
from app.connectors.sources.zendesk.proposed_mappings import PROPOSED_MAPPINGS
from app.modules.attributes.definition import AttributeType, Cardinality

if TYPE_CHECKING:
    from collections.abc import Mapping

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
#: Types left out on purpose, so a reader of the map sees they were weighed (see the table above).
NOT_ATTRIBUTES = frozenset({"textarea", "partialcreditcard", "lookup", "multi_lookup"})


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
    """By the numeric id, so a field created later never pushes out one already kept."""
    return (int(field_id), field_id) if field_id.isdigit() else (2**63, field_id)


class ZendeskAttributeSource(AttributeSource):
    log_name = "zendesk"
    record_audiences = frozenset({STAFF, END_USER})
    proposed_mappings = PROPOSED_MAPPINGS
    deprecates_removed = True

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        kind = FIELD_TYPES.get(str(raw.get("type") or ""))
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
            audiences=(self.record_audiences if raw.get("visible_in_portal") is True and not deactivated
                       else frozenset({STAFF})),
            enum_values=_options(raw) if attr_type is AttributeType.ENUM else (),
            deprecated=deactivated,
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        return raw

    def field_order(self, field_id: str) -> tuple[Any, ...]:
        return _field_order(field_id)

    def record_fields(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        return {str(f.get("id")): f.get("value") for f in record.get("custom_fields") or ()
                if isinstance(f, dict) and f.get("id") is not None}

    def declaration(self) -> ConnectorDeclaration:
        return ZENDESK_DECLARATION


SOURCE = ZendeskAttributeSource()


def attribute_kit_for(connector_id: str, connector_name: str) -> AttributeKit:
    return AttributeKit(SOURCE, connector_id, connector_name)
