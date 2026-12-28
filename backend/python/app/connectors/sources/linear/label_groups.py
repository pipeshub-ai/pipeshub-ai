"""Linear label groups as attribute catalog entries and record attribute values.

Linear has no custom fields. A label group is its typed field: a group label (``isGroup``) whose child labels are the
options. The child's id is the stored value, so renaming a group or an option changes the catalog and no record.

The catalog is shown to whoever reads the connector, and Linear shows a team's labels only to those who see the team.
So a group is open only when it and every one of its options belong to the workspace; any other one is restricted.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.core.attributes.kit import AttributeKit
from app.connectors.core.attributes.source import AttributeSource, FieldSpec
from app.modules.attributes.definition import AttributeType, Cardinality

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

#: Part of every stored key: never change it.
KIND = "labelgroup"
MEMBER = "member"
GUEST = "guest"


class LinearAttributeSource(AttributeSource):
    log_name = "linear"
    record_audiences = frozenset({MEMBER, GUEST})

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        """``raw`` is an item of ``group_definitions``."""
        options = raw.get("options") or []
        workspace_wide = not raw.get("team") and not any(o.get("team") for o in options)
        return FieldSpec(
            field_id=str(raw.get("id") or ""), label=str(raw.get("name") or "").strip(), type=AttributeType.ENUM,
            audiences=self.record_audiences if workspace_wide else None,
            # A group may let an issue hold several of its labels, and its setting can change without the issues doing so.
            cardinality=Cardinality.MANY,
            enum_values=tuple((str(o["id"]), str(o.get("name") or o["id"])) for o in options), kind=KIND,
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        return raw


SOURCE = LinearAttributeSource()


def attribute_kit_for(connector_id: str, connector_name: str) -> AttributeKit:
    return AttributeKit(SOURCE, connector_id, connector_name)


def group_definitions(labels: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Each label group with its options. Archived options come first, so where two share a name the live one is the
    one a filter by that name finds."""
    labels = list(labels)
    options: dict[str, list[Mapping[str, Any]]] = {}
    for label in sorted(labels, key=lambda x: (not x.get("archivedAt"), str(x.get("id")))):
        if parent := (label.get("parent") or {}).get("id"):
            options.setdefault(parent, []).append(label)
    return [
        {"id": g.get("id"), "name": g.get("name"), "team": g.get("team"), "options": options.get(str(g.get("id")), [])}
        for g in labels if g.get("isGroup")
    ]


def group_of_labels(labels: Iterable[Mapping[str, Any]]) -> dict[str, str | None]:
    """The group of every label, None for a label in none."""
    return {str(x["id"]): (x.get("parent") or {}).get("id") for x in labels if x.get("id")}


def issue_groups(label_ids: Iterable[str], group_of: Mapping[str, str | None]) -> dict[str, list[str]] | None:
    """An issue's labels by group; None when a label is not in ``group_of``, since it may be an option of any group."""
    out: dict[str, list[str]] = {}
    for label_id in label_ids:
        if label_id not in group_of:
            return None
        if group := group_of[label_id]:
            out.setdefault(group, []).append(label_id)
    return out
