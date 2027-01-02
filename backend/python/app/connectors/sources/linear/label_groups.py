"""Linear label groups and issue properties as attribute catalog entries and record attribute values.

Linear has no custom fields. A label group is its typed field: a group label (``isGroup``) whose child labels are the
options. The child's id is the stored value, so renaming a group or an option changes the catalog and no record.

The catalog is shown to whoever reads the connector, and Linear shows a team's labels only to those who see the team.
So a group is open only when it and every one of its options belong to the workspace; any other one is restricted.

Issue properties Linear filters on that no shared record field holds (``BUILTIN_SPECS``) join every definitions pass
(``pass_definitions``), as Zendesk's do. Their ids are words under their own kind, so they never meet a label id.
Linear has no field-level access: whoever opens an issue sees all of them, so they are open to every reader of the
record. Each comes from the issue payload the listing already returns (``issue_builtin_values``).
https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql (``type Issue``)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.core.attributes.kit import AttributeKit
from app.connectors.core.attributes.source import AttributeSource, FieldSpec
from app.modules.attributes.claims import Unreadable
from app.modules.attributes.definition import AttributeType, Cardinality

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

#: Part of every stored key: never change it.
KIND = "labelgroup"
MEMBER = "member"
GUEST = "guest"
#: Part of every stored key of an issue property: never change it.
ISSUE_KIND = "issue"
#: Marks a definition the connector adds (``BUILTIN_DEFINITIONS``); no label carries it.
BUILTIN_MARK = "pipeshub_builtin"
_EVERYONE = frozenset({MEMBER, GUEST})
#: ``WorkflowState.type``: "One of triage, backlog, unstarted, started, completed, canceled, duplicate" (Linear's SDL).
STATE_TYPES = (("triage", "Triage"), ("backlog", "Backlog"), ("unstarted", "Unstarted"), ("started", "Started"),
               ("completed", "Completed"), ("canceled", "Canceled"), ("duplicate", "Duplicate"))


def _date(field_id: str, label: str, *aliases: str) -> FieldSpec:
    return FieldSpec(field_id, label, AttributeType.DATE, _EVERYONE, aliases=aliases, kind=ISSUE_KIND)


BUILTIN_SPECS: dict[str, FieldSpec] = {s.field_id: s for s in (
    # Linear's statuses are per team; their type is the one every team shares, and the only way to tell triage from
    # backlog, which both map to the same state category.
    FieldSpec("state_type", "Status type", AttributeType.ENUM, _EVERYONE, enum_values=STATE_TYPES, kind=ISSUE_KIND,
              aliases=("State type", "Workflow state type", "Status category")),
    _date("started_at", "Started date", "Started"),
    _date("completed_at", "Completed date", "Completed"),
    # Linear sets it for a duplicate too.
    _date("canceled_at", "Canceled date", "Canceled"),
    _date("triaged_at", "Triaged date", "Triaged"),
    _date("added_to_cycle_at", "Added to cycle date", "Added to cycle"),
    _date("sla_started_at", "SLA start date", "SLA started"),
    _date("sla_high_risk_at", "SLA high risk date", "SLA high risk"),
    _date("sla_breaches_at", "SLA breach date", "SLA", "SLA deadline", "SLA breaches at"),
)}
BUILTIN_DEFINITIONS: tuple[dict[str, Any], ...] = tuple({"id": i, BUILTIN_MARK: True} for i in BUILTIN_SPECS)
#: The issue payload's field for each date property.
BUILTIN_DATES: dict[str, str] = {
    "started_at": "startedAt", "completed_at": "completedAt", "canceled_at": "canceledAt", "triaged_at": "triagedAt",
    "added_to_cycle_at": "addedToCycleAt", "sla_started_at": "slaStartedAt", "sla_high_risk_at": "slaHighRiskAt",
    "sla_breaches_at": "slaBreachesAt",
}


class LinearAttributeSource(AttributeSource):
    log_name = "linear"
    record_audiences = frozenset({MEMBER, GUEST})
    # No pass of Linear reads a chunk past the first: values come only from the issue listing.
    pinned_fields = frozenset(BUILTIN_SPECS)

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        """``raw`` is an item of ``group_definitions``."""
        if raw.get(BUILTIN_MARK) is True:
            return BUILTIN_SPECS.get(str(raw.get("id") or ""))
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

    def field_order(self, field_id: str) -> tuple[Any, ...]:
        # The properties first, so the catalog's bound on definitions never leaves one out.
        return (field_id not in BUILTIN_SPECS, field_id)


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


def pass_definitions(labels: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Every definition of a pass: the label groups, then the issue properties. ``group_definitions`` alone is what
    Linear lists, the shape the adapter's conformance case checks."""
    return [*group_definitions(labels), *(dict(d) for d in BUILTIN_DEFINITIONS)]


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


def issue_builtin_values(issue: Mapping[str, Any]) -> dict[str, Any]:
    """The issue's properties by field id. One the payload does not carry was not asked for (an older query, a partial
    read): ``Unreadable``, so it reads unknown, never none. A status type Linear added since is unknown too."""
    out: dict[str, Any] = {}
    state = issue.get("state")
    state_type = state.get("type") if isinstance(state, dict) else None
    out["state_type"] = state_type if state_type in dict(STATE_TYPES) else Unreadable.READ_FAILED
    for field_id, name in BUILTIN_DATES.items():
        if name not in issue:
            out[field_id] = Unreadable.READ_FAILED
        elif issue[name]:
            out[field_id] = issue[name]
    return out
