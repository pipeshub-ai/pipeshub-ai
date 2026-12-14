"""The structured fields a demo record's source system would hold.

The fixture writes them on the record's header line, as each system shows them
(``**Status:** Solved · **Resolved:** 2026-02-13 · **Priority:** Normal``, a Jira
issue's ``**Fix version:**``, ``**Sprint:**``, ``**Story points:**``,
``**Components:**`` and ``**Labels:**``, a GitHub issue's ``**Milestone:**``, a
Linear project's ``**Health:**``, ``**Progress:**``, ``**Start date:**``,
``**Target date:**`` and ``**Completed:**``, and the same status and dates on
a release or iteration); a real connector reads the same
values from its API. Builders set them on the record through the real
connectors' value mapper and state category rules, so a status, state category or priority is
stored exactly as a production sync would store it.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from app.connectors.core.work_periods import work_period_state_category
from app.connectors.sources.linear.connector import (
    PROJECT_HEALTH,
    PROJECT_STATE_CATEGORIES,
    linear_calendar_date_ms,
)
from app.connectors.sources.salesforce.connector import (
    SalesforceCase,
    SalesforceConnector,
)
from app.connectors.sources.zendesk.connector import (
    TICKET_STATE_CATEGORIES as ZENDESK_STATE_CATEGORIES,
)
from app.connectors.utils.value_mapper import map_priority, map_status
from app.models.entities import Status
from app.models.work_state import StateCategory

# A value ends at the next field, a bracket, a sentence or a dash: "Closed —
# not needed" is Closed, "In progress. Renewal due 1 June" In progress. A dot
# inside a word stays, so "flow-engine 2026.04.28" and "2.5" are whole.
_HEADER_FIELD = re.compile(
    r"\*\*(Status|Priority|Product|Stage|Resolved|Close date|Resolution|Fix versions?|Sprints?"
    r"|Story points|Components?|Labels?|Milestone|Health|Progress|Start date|Target date|Completed):\*\*"
    r"\s*((?:[^·\n(.—]|\.(?=\S))+)",
)
# Header names a system shows in the singular or plural, read under one key.
_KEY_ALIASES = {
    "fix version": "fix versions", "sprint": "sprints", "component": "components", "label": "labels",
}
# Jira resolutions for work dropped rather than done; Jira files them under its
# done category, which would count abandoned work as shipped.
_DROPPED_RESOLUTIONS = frozenset({"won't do", "won't fix", "duplicate", "cannot reproduce", "declined"})
# Salesforce sets IsClosed from the org's case status definitions; Acme keeps
# the defaults, where New, Working and Escalated are open and Closed is closed.
_SALESFORCE_CLOSED_CASE_STATUSES = frozenset({"closed"})
# Acme's Zendesk custom statuses by the status category each sits in. Zendesk
# reports the category as the ticket's status and the label only for display.
_ZENDESK_CUSTOM_STATUS_CATEGORIES = {"approved": "solved", "resolved": "solved"}
# Linear's default project statuses by the name the workspace shows, as the
# status type the API returns with them.
_LINEAR_STATUS_TYPES = {
    "backlog": "backlog", "planned": "planned", "in progress": "started",
    "paused": "paused", "completed": "completed", "canceled": "canceled",
}
# Linear's health labels as the API spells them.
_LINEAR_HEALTH = {"on track": "onTrack", "at risk": "atRisk", "off track": "offTrack"}
# Deals write "**Amount (ARR):** $54,000" and the sample "**Amount:** $96,000": the bold closes after the colon.
_AMOUNT = re.compile(r"Amount(?: \(ARR\))?:(?:\*\*)?\s*\$([\d,]+)")


def header_fields(body: str) -> dict[str, str]:
    """``{"status": "Solved", ...}`` from a body's header line, as written; first value wins."""
    found: dict[str, str] = {}
    for name, value in _HEADER_FIELD.findall(body):
        key = name.lower()
        found.setdefault(_KEY_ALIASES.get(key, key), " ".join(value.split()))
    if amount := _AMOUNT.search(body):
        found.setdefault("amount", amount.group(1).replace(",", ""))
    return found


def _epoch_ms(day: str) -> int:
    return int(dt.datetime.combine(dt.date.fromisoformat(day), dt.time(), tzinfo=dt.UTC).timestamp() * 1000)


def ticket_fields(rec: dict[str, Any]) -> dict[str, Any]:
    """Status (mapped and as shown), priority and resolved date for a ticket or case."""
    header = header_fields(rec.get("body") or "")
    fields: dict[str, Any] = {}
    if status := header.get("status"):
        fields["status"] = map_status(status)
        fields["source_status"] = status
    if priority := header.get("priority"):
        fields["priority"] = map_priority(priority)
    if resolved := header.get("resolved"):
        fields["resolved_at"] = _epoch_ms(resolved)
    fields.update(_work_fields(header))
    return fields


def case_fields(rec: dict[str, Any]) -> dict[str, Any]:
    """A Salesforce case's fields, with the state category the Salesforce connector derives from IsClosed."""
    fields = ticket_fields(rec)
    if shown := fields.get("source_status"):
        row = SalesforceCase(Status=shown, IsClosed=shown.lower() in _SALESFORCE_CLOSED_CASE_STATUSES)
        fields["state_category"] = SalesforceConnector._case_state_category(row)
    return fields


def zendesk_ticket_fields(rec: dict[str, Any]) -> dict[str, Any]:
    """A Zendesk ticket's fields, with the status and state category the Zendesk connector
    reads from the ticket's status category; a custom status shows only as the label."""
    fields = ticket_fields(rec)
    if shown := fields.get("source_status"):
        category = _ZENDESK_CUSTOM_STATUS_CATEGORIES.get(shown.lower(), shown.lower())
        fields["status"] = map_status(category)
        fields["state_category"] = ZENDESK_STATE_CATEGORIES.get(category)
    return fields


def github_issue_fields(rec: dict[str, Any]) -> dict[str, Any]:
    """A GitHub issue's fields. GitHub has only open and closed, and an issue a
    pull request closes ("Closed by #211") is closed as completed."""
    fields = ticket_fields(rec)
    shown = fields.get("source_status")
    if shown is None:
        return fields
    closed = shown.lower().startswith("closed")
    fields["status"] = Status.DONE if closed else Status.OPEN
    fields["state_category"] = StateCategory.DONE if closed else StateCategory.OPEN
    return fields


def project_fields(rec: dict[str, Any]) -> dict[str, Any]:
    """Status, state category, health, progress, priority and dates for a Linear project,
    stored as the Linear connector stores them."""
    header = header_fields(rec.get("body") or "")
    fields: dict[str, Any] = {}
    if status := header.get("status"):
        fields["status"] = status
        fields["state_category"] = PROJECT_STATE_CATEGORIES.get(_LINEAR_STATUS_TYPES.get(status.lower(), ""))
    if health := header.get("health"):
        fields["health"] = PROJECT_HEALTH.get(_LINEAR_HEALTH.get(health.lower(), ""))
    if progress := header.get("progress"):
        fields["progress"] = float(progress.rstrip("%")) / 100
    if priority := header.get("priority"):
        fields["priority"] = priority
    for key, field in (("start date", "start_date"), ("target date", "target_date")):
        if day := header.get(key):
            fields[field] = linear_calendar_date_ms(day)
    if completed := header.get("completed"):
        fields["completed_at"] = _epoch_ms(completed)
    return fields


def work_period_fields(rec: dict[str, Any], *, iteration: bool) -> dict[str, Any]:
    """Status, state category and dates for a release or iteration, as the connectors
    store them: a version's or milestone's status as shown (Released), a
    sprint's or cycle's state in lower case (active)."""
    header = header_fields(rec.get("body") or "")
    fields: dict[str, Any] = {}
    if status := header.get("status"):
        fields["status"] = status.lower() if iteration else status
        fields["state_category"] = work_period_state_category(status)
    for key, field in (("start date", "start_date"), ("target date", "target_date"), ("completed", "completed_at")):
        if day := header.get(key):
            fields[field] = _epoch_ms(day)
    return fields


def _names(value: str) -> list[str]:
    return [name.strip() for name in value.split(",") if name.strip()]


def _work_fields(header: dict[str, str]) -> dict[str, Any]:
    """Releases, sprints, points, components, labels and milestone, and
    cancelled for a dropped resolution, on the TicketRecord fields a real sync fills."""
    fields: dict[str, Any] = {}
    for key, field in (("fix versions", "fix_versions"), ("sprints", "iterations"),
                       ("components", "components"), ("labels", "labels")):
        if value := header.get(key):
            fields[field] = _names(value)
    if points := header.get("story points"):
        fields["story_points"] = float(points)
    if milestone := header.get("milestone"):
        fields["milestone"] = milestone
    if header.get("resolution", "").lower() in _DROPPED_RESOLUTIONS:
        fields["state_category"] = StateCategory.CANCELLED
    return fields


def deal_fields(rec: dict[str, Any]) -> dict[str, Any]:
    """Amount, close date and outcome for a deal; "Closed Won" and "Closed Lost" close it."""
    header = header_fields(rec.get("body") or "")
    fields: dict[str, Any] = {}
    if amount := header.get("amount"):
        fields["amount"] = float(amount)
    if close := header.get("close date"):
        fields["close_date"] = close
    if stage := header.get("stage"):
        closed = stage.lower().startswith("closed")
        fields["is_closed"] = closed
        fields["is_won"] = closed and "won" in stage.lower()
    return fields
