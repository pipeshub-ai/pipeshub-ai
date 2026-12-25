"""The custom fields a site added to its Jira, as lines of an opened ticket.

``field_registry`` curates the few custom fields every Jira may have. A site's
own (product area, cost centre, time to resolve) are known only from its field list,
and shown under the names the site gave them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

from app.connectors.sources.atlassian.core.adf_markdown import adf_to_markdown
from app.connectors.sources.atlassian.jira.enrichment.value_formatter import (
    _format_person,
)
from app.utils.inert_text import inert_line

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

#: Fields asked for with an opened ticket, in the order they are shown.
MAX_ASKED_FIELDS = 500
MAX_SHOWN_FIELDS = 40
MAX_VALUE_CHARS = 300
MAX_LABEL_CHARS = 80
MAX_SECTION_CHARS = 4_000

SECTION_HEADER = "Custom Fields:"
NOT_READ_LINE = "Custom Fields: could not be read from Jira just now; the ticket may have some."
NOT_RETURNED_LINE = (
    "Custom Fields: Jira no longer returns this issue; it may have been deleted or hidden from the connector. "
    "The details above are from the last sync."
)

UNCONFIRMED_LINE = (
    "Custom Fields: Jira did not confirm the connector's account just now; the ticket may have more than are shown here."
)

_STANDARD = "com.atlassian.jira.plugin.system.customfieldtypes:"
#: The types shown, by the order they are shown in: one choice, a number or a date says the most in the least room and is
#: what a ticket is judged by, then other short values, then links and long text. The field list says nothing about which
#: fields a site uses most, and an id only tells a field's age.
#: An allow-list. A type that points at an issue or a project, or one an app defines, may name something the viewer
#: cannot open, and there is no reference here to check it by.
_SHOWN_TYPES = {_STANDARD + kind: rank for rank, kinds in enumerate((
    ("select", "radiobuttons", "cascadingselect", "float", "datepicker", "datetime"),
    ("multiselect", "multicheckboxes", "labels", "userpicker", "multiuserpicker", "version", "multiversion", "textfield"),
    ("url", "textarea"),
)) for kind in kinds}


class SiteField(NamedTuple):
    field_id: str
    label: str
    rank: int = 0


# connector_id -> the site's fields, as of the last field list read (field_discovery reads and expires it).
_site_fields: dict[str, list[SiteField]] = {}


def _order(field: SiteField) -> tuple[int, int, str]:
    number = field.field_id.rpartition("_")[2]
    return (field.rank, int(number) if number.isdecimal() else 2**63, field.field_id)


def parse_site_fields(fields_list: Iterable[Mapping[str, Any]]) -> list[SiteField]:
    """The fields of a Jira field list whose values can be shown, in the order they are shown."""
    found: dict[str, SiteField] = {}
    for raw in fields_list:
        schema = raw.get("schema")
        kind = schema.get("custom") if isinstance(schema, dict) else None
        field_id, name = raw.get("id"), " ".join(str(raw.get("name") or "").split())
        if isinstance(kind, str) and kind in _SHOWN_TYPES and isinstance(field_id, str) and field_id and name:
            found[field_id] = SiteField(field_id, name, _SHOWN_TYPES[kind])
    return sorted(found.values(), key=_order)


def remember_site_fields(connector_id: str, fields_list: Iterable[Mapping[str, Any]]) -> None:
    _site_fields[connector_id] = parse_site_fields(fields_list)


def forget_site_fields(connector_id: str) -> None:
    _site_fields.pop(connector_id, None)


def site_fields(connector_id: str) -> list[SiteField] | None:
    """None when this site's field list was never read."""
    return _site_fields.get(connector_id)


def asked_field_ids(fields: Sequence[SiteField] | None) -> list[str]:
    return [f.field_id for f in (fields or ())[:MAX_ASKED_FIELDS]]


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _shown(text: str, limit: int) -> str:
    """At most ``limit`` characters of ``text``, on one line and inside its record. Escaping only adds characters, so the
    first ``limit`` of the result never need more than that of ``text``; the rest is for a tag that starts before the cut."""
    return _clip(inert_line(text[: 2 * limit]), limit)


def _value_text(raw: Any) -> str:  # noqa: ANN401 - a Jira field value
    """All of a value as Jira shows it; empty for one that names nothing (a person without a name, an option without a value)."""
    if isinstance(raw, list):
        return ", ".join(filter(None, map(_value_text, raw)))
    if isinstance(raw, dict):
        if raw.get("type") == "doc":
            return adf_to_markdown(raw)
        if "value" in raw:
            child = raw.get("child")
            parts = (raw["value"], child.get("value") if isinstance(child, dict) else None)
            return " / ".join(str(part) for part in parts if part not in (None, ""))
        # The issue is read with the connector's account, which may be given an email address the asker is not.
        return str(_format_person({**raw, "emailAddress": None}) or "")
    if isinstance(raw, float) and raw.is_integer():
        return str(int(raw))
    return "" if raw is None else str(raw)


def site_field_lines(
    issue: Mapping[str, Any], fields: Sequence[SiteField] | None, already_shown: Mapping[str, str] | None = None,
    printed: Mapping[str, str] | None = None,
) -> list[str]:
    """The ``Custom Fields`` section of ``issue``: its filled fields, in the order of ``fields``.

    ``already_shown`` are the fields the ticket's own lines carry: id to the label used there. Two fields shown under one
    name give one line when their values are equal, else a line each, the later one with its field id. What a cap leaves
    out, or was never asked for, is counted.
    ``printed`` gives, by label, the value such a line shows where it is not this issue's.
    """
    if fields is None:
        return [NOT_READ_LINE]
    values = issue.get("fields") or {}
    already_shown = already_shown or {}
    site_names = {f.field_id: f.label for f in fields}
    # label as shown -> the (full name, full value) pairs shown under it
    seen: dict[str, set[tuple[str, str]]] = {}

    def shown_as(name: str) -> tuple[str, set[tuple[str, str]]]:
        label = _shown(name, MAX_LABEL_CHARS)
        return label, seen.setdefault(label.casefold(), set())

    for field_id, label in already_shown.items():
        if value := " ".join(((printed or {}).get(label) or _value_text(values.get(field_id))).split()):
            for name in {label, site_names.get(field_id, label)}:
                shown_as(name)[1].add((name.casefold(), value))
    lines: list[str] = []
    room = MAX_SECTION_CHARS
    left_out = 0
    for field in fields:
        value = " ".join(_value_text(values.get(field.field_id)).split())
        if not value or field.field_id in already_shown:
            continue
        label, same_label = shown_as(field.label)
        if (field.label.casefold(), value) in same_label:
            continue
        if same_label:
            label = f"{label} ({field.field_id})"
        same_label.add((field.label.casefold(), value))
        line = f"* {label}: {_shown(value, MAX_VALUE_CHARS)}"
        if len(lines) >= MAX_SHOWN_FIELDS or len(line) > room:
            left_out += 1
            continue
        room -= len(line)
        lines.append(line)
    if left_out:
        lines.append(f"({left_out} more filled custom fields not shown)")
    if not_asked := len(fields[MAX_ASKED_FIELDS:]):
        lines.append(f"({not_asked} of this site's custom fields were not looked up)")
    return [SECTION_HEADER, *lines] if lines else []
