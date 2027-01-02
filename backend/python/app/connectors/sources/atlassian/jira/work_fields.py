"""The work fields of a Jira issue: status category, fix versions, sprints and story points.

Shared by the Jira Cloud and Data Center connectors. The sprint and story point
fields are custom fields whose ids differ per site, so they are found once from
the site's field list (``work_field_ids``) and read from each issue the search
already returned; no issue costs an extra call.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from app.connectors.sources.atlassian.jira.enrichment.field_discovery import (
    custom_field_ids_by_key,
)
from app.models.entities import Record, Status, TicketRecord
from app.models.work_state import StateCategory

if TYPE_CHECKING:
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

# Keys of field_registry.CUSTOM_FIELD_SCHEMAS, so the live enrichment and the sync
# read the same fields.
SPRINT_KEY = "sprint"
STORY_POINTS_KEY = "story_points"

# System fields work_fields_of reads besides `status`; each connector's issue search names them.
WORK_SYSTEM_FIELDS: list[str] = ["labels", "components", "fixVersions", "resolution"]

_CATEGORY_BY_STATUS_KEY: dict[str, StateCategory] = {
    "new": StateCategory.NOT_STARTED,
    "indeterminate": StateCategory.IN_PROGRESS,
    "done": StateCategory.DONE,
}

# The fixed status a status takes when its name maps to none: Jira's statusCategory key, whose documented values are new,
# indeterminate and done. The fourth, "undefined", says nothing about the work, so it gives no status.
_STATUS_BY_CATEGORY_KEY: dict[str, Status] = {
    "new": Status.NEW,
    "indeterminate": Status.IN_PROGRESS,
    "done": Status.DONE,
}

# Resolutions that close an issue without the work being done, compared letters only
# and case-folded, so "Won't Do", "Won’t do" and "WONT DO" all match. Jira gives a
# resolution no category of its own.
CANCELLED_RESOLUTIONS: frozenset[str] = frozenset({
    "wontdo",
    "wontfix",
    "duplicate",
    "cannotreproduce",
    "declined",
})

_SPRINT_STATE_RANK: dict[str, int] = {"active": 0, "future": 1, "closed": 2}

# Data Center's v2 API writes a sprint as "...Sprint@1a2b[id=1,state=CLOSED,name=S 1,...]".
# Splitting only before a known key keeps a comma inside a sprint name.
_DC_SPRINT_KEYS = (
    "id", "rapidViewId", "state", "name", "goal", "startDate", "endDate", "completeDate",
    "activatedDate", "sequence", "autoStartStop", "incompleteIssuesDestinationId", "synced",
)
_DC_SPRINT_SPLIT = re.compile(r",(?=(?:" + "|".join(_DC_SPRINT_KEYS) + r")=)")
_DC_SPRINT_BODY = re.compile(r"\[(.*)\]\s*$", re.DOTALL)


@dataclass(frozen=True)
class WorkFieldIds:
    """This site's sprint and story point field ids; empty when the site has none."""

    sprint: tuple[str, ...] = ()
    story_points: tuple[str, ...] = ()
    # (field id, the site's name for it), for the fields above that the list names; what answers call a field.
    names: tuple[tuple[str, str], ...] = field(default=(), compare=False)

    def custom_fields(self) -> list[str]:
        return [*self.sprint, *self.story_points]

    def name_of(self, field_id: str) -> str | None:
        return next((name for fid, name in self.names if fid == field_id), None)


def work_field_ids(fields_list: object) -> WorkFieldIds | None:
    """Read from the answer of GET /field (Cloud v3 or Data Center v2); None when that answer is not a list of objects.

    A row that is not an object may be the site's story point field, so a list holding one says nothing about which
    fields the site has: reading it as "none" would publish a declaration without ``points``.
    """
    if not isinstance(fields_list, list) or not all(isinstance(f, dict) for f in fields_list):
        return None
    rows = fields_list
    found = custom_field_ids_by_key(rows, (SPRINT_KEY, STORY_POINTS_KEY))
    wanted = {*found.get(SPRINT_KEY, ()), *found.get(STORY_POINTS_KEY, ())}
    names = {
        str(row.get("id") or row.get("key")): row["name"].strip()
        for row in rows
        if str(row.get("id") or row.get("key")) in wanted and isinstance(row.get("name"), str) and row["name"].strip()
    }
    return WorkFieldIds(
        sprint=tuple(found.get(SPRINT_KEY, ())),
        story_points=tuple(found.get(STORY_POINTS_KEY, ())),
        names=tuple(sorted(names.items())),
    )


def _resolution_cancels(resolution: object) -> bool:
    name = resolution.get("name") if isinstance(resolution, dict) else resolution
    if not isinstance(name, str):
        return False
    return re.sub(r"[^a-z]", "", name.casefold()) in CANCELLED_RESOLUTIONS


def jira_state_category(status: object, resolution: object) -> StateCategory | None:
    """Jira's status category, CANCELLED for a done issue resolved as not to be done.

    The resolution is read only on a done status: workflows that reopen an issue
    without clearing its resolution would otherwise show open work as cancelled.
    """
    category = status.get("statusCategory") if isinstance(status, dict) else None
    key = category.get("key") if isinstance(category, dict) else None
    found = _CATEGORY_BY_STATUS_KEY.get(str(key).lower()) if key else None
    if found is StateCategory.DONE and _resolution_cancels(resolution):
        return StateCategory.CANCELLED
    return found


def jira_status(status: object, mapped: object) -> Status | None:
    """The fixed status of a Jira status: ``mapped`` (the value mapper's answer for its name) when that is a Status,
    else its category's. A name the mapper does not know (Declined, Waiting for customer) is never stored raw in the
    fixed field; the connector keeps it as ``source_status``."""
    if isinstance(mapped, Status):
        return mapped
    category = status.get("statusCategory") if isinstance(status, dict) else None
    key = category.get("key") if isinstance(category, dict) else None
    return _STATUS_BY_CATEGORY_KEY.get(key.lower()) if isinstance(key, str) else None


def _names(values: object) -> list[str]:
    names: list[str] = []
    for value in values if isinstance(values, list) else []:
        name = value.get("name") if isinstance(value, dict) else value
        if isinstance(name, str) and name.strip() and name.strip() not in names:
            names.append(name.strip())
    return names


def _parse_dc_sprint(value: str) -> dict[str, Any] | None:
    body = _DC_SPRINT_BODY.search(value)
    if not body:
        return None
    sprint: dict[str, Any] = {}
    for part in _DC_SPRINT_SPLIT.split(body.group(1)):
        key, sep, raw = part.partition("=")
        if sep:
            sprint[key.strip()] = None if raw == "<null>" else raw
    return sprint if sprint.get("name") else None


def _timestamp(value: object) -> float:
    if not isinstance(value, str) or not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _sprint_id(sprint: dict[str, Any]) -> int:
    try:
        return int(sprint.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def sprints_of(value: object) -> list[dict[str, Any]]:
    """The sprints a sprint field holds, as Cloud's objects or parsed from Data Center's strings."""
    sprints: list[dict[str, Any]] = []
    for item in value if isinstance(value, list) else []:
        sprint = _parse_dc_sprint(item) if isinstance(item, str) else item
        if isinstance(sprint, dict) and isinstance(sprint.get("name"), str):
            sprints.append(sprint)
    return sprints


def sprint_external_id(project_id: str, sprint_id: object) -> str:
    """The external id of a sprint's ITERATION record in ``project_id`` (``work_periods.sprint_period``)."""
    return f"jira-sprint-{project_id}-{sprint_id}"


def _sprints_in_order(value: object) -> list[dict[str, Any]]:
    """Active first, then future in Jira's order, then closed most recent first."""

    def order(sprint: dict[str, Any]) -> tuple[int, float, int]:
        rank = _SPRINT_STATE_RANK.get(str(sprint.get("state") or "").lower(), len(_SPRINT_STATE_RANK))
        if rank != _SPRINT_STATE_RANK["closed"]:
            return rank, 0.0, 0
        ended = _timestamp(sprint.get("completeDate")) or _timestamp(sprint.get("endDate"))
        return rank, -ended, -_sprint_id(sprint)

    return sorted(sprints_of(value), key=order)


def sprint_names(value: object) -> list[str]:
    """Sprint names, active first, then future in Jira's order, then closed most recent first."""
    return _names(_sprints_in_order(value))


def sprint_record_ids(value: object, project_id: str) -> list[str]:
    """The external ids of the ITERATION records of these sprints, in ``sprint_names``' order: two sprints of
    the same name stay two."""
    if not project_id:
        return []
    return list(dict.fromkeys(
        sprint_external_id(project_id, sprint["id"]) for sprint in _sprints_in_order(value) if sprint.get("id")
    ))


def story_points_of(fields: dict[str, Any], field_ids: tuple[str, ...]) -> float | None:
    """The first story point field the issue fills; a site can have several."""
    for field_id in field_ids:
        value = fields.get(field_id)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return float(value)
    return None


def work_fields_of(fields: dict[str, Any], ids: WorkFieldIds | None) -> dict[str, Any]:
    """TicketRecord keyword arguments. Sprints and story points are left out, for
    ``with_stored_work_fields`` to keep, when they were not read: without ``ids`` (the
    field list could not be read), or when the issue's answer has none of their fields
    (a field configuration can hide one from an issue). A field answered empty (null) is
    read: it clears the stored value."""
    work: dict[str, Any] = {
        "state_category": jira_state_category(fields.get("status"), fields.get("resolution")),
        "labels": _names(fields.get("labels")),
        "components": _names(fields.get("components")),
        "fix_versions": _names(fields.get("fixVersions")),
    }
    if ids is None:
        return work
    # A site with no such field has none to read: that is read too, as empty.
    sprint_fields = [field_id for field_id in ids.sprint if field_id in fields]
    if sprint_fields or not ids.sprint:
        work["iterations"] = list(dict.fromkeys(
            name for field_id in sprint_fields for name in sprint_names(fields.get(field_id))
        ))
        project_id = str((fields.get("project") or {}).get("id") or "")
        work["iteration_ids"] = list(dict.fromkeys(
            record_id for field_id in sprint_fields
            for record_id in sprint_record_ids(fields.get(field_id), project_id)
        ))
    point_fields = tuple(field_id for field_id in ids.story_points if field_id in fields)
    if point_fields or not ids.story_points:
        work["story_points"] = story_points_of(fields, point_fields)
    return work


_STORED_WORK_FIELDS = ("iterations", "iteration_ids", "story_points")


def work_fields_unread(work: dict[str, Any]) -> bool:
    """Whether ``work`` lacks sprints or story points, so the stored ticket must supply them.

    The external-id lookup returns a base Record; the caller then reads the ticket
    itself, which happens only when a work field was not read.
    """
    return any(key not in work for key in _STORED_WORK_FIELDS)


def with_stored_work_fields(work: dict[str, Any], stored: Record | None) -> dict[str, Any]:
    """Sprints and story points the sync could not read stay as stored, not cleared."""
    if not work_fields_unread(work):
        return work
    kept = dict(work)
    if isinstance(stored, TicketRecord):
        kept.setdefault("iterations", list(stored.iterations or []))
        kept.setdefault("iteration_ids", list(stored.iteration_ids or []))
        kept.setdefault("story_points", stored.story_points)
    return kept


class StoredTicketUnreadError(RuntimeError):
    """A stored ticket whose sprints or story points must be kept could not be read as a ticket."""


async def stored_work_ticket(
    processor: DataSourceEntitiesProcessor, connector_id: str, existing: Record | None, work: dict[str, Any],
) -> Record | None:
    """The stored record ``with_stored_work_fields`` keeps sprints and story points from.

    The ticket itself is read only when a work field was not read. A failed read
    raises, and so does a stored ticket the store cannot build (both graph stores
    answer None for it): taken for "nothing stored", the write would clear its
    sprints and points, so the issue fails to build and is read again later. A
    placeholder is a base Record with no ticket behind it, so nothing is stored
    to keep and its promotion goes ahead.
    """
    if existing is None or not work_fields_unread(work):
        return existing
    typed = await processor.get_typed_record_by_external_id(
        connector_id, existing.external_record_id, raise_on_error=True,
    )
    if typed is None and not existing.is_placeholder:
        raise StoredTicketUnreadError(f"the stored ticket {existing.external_record_id} could not be read")
    return typed


__all__ = [
    "CANCELLED_RESOLUTIONS",
    "WORK_SYSTEM_FIELDS",
    "StoredTicketUnreadError",
    "WorkFieldIds",
    "jira_state_category",
    "jira_status",
    "sprint_external_id",
    "sprint_names",
    "sprint_record_ids",
    "sprints_of",
    "story_points_of",
    "stored_work_ticket",
    "with_stored_work_fields",
    "work_field_ids",
    "work_fields_unread",
    "work_fields_of",
]
