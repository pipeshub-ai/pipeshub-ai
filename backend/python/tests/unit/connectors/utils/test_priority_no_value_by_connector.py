"""Pinned: what the shared priority mapper, and the sources that call it directly, store for "no priority".

Linear's "No priority" (priority 0) is stored as no value by the Linear connector itself, not through the shared mapper,
so these stay as they are: ``none``, ``no priority``, ``0`` and ``p0`` map to UNKNOWN for every other caller. Zendesk,
Zammad and Jira are pinned in their own connector tests (``test_priority_as_stored_today``).
"""

import pytest

from app.connectors.sources.demo.fields import ticket_fields
from app.connectors.sources.github_teams.issues import _priority_from_issue_field_values
from app.connectors.utils.value_mapper import ValueMapper, map_priority
from app.models.entities import Priority


@pytest.mark.parametrize(("sent", "stored"), [
    (None, None), ("", None),
    ("none", Priority.UNKNOWN), ("None", Priority.UNKNOWN), ("no priority", Priority.UNKNOWN), ("No Priority", Priority.UNKNOWN),
    ("0", Priority.UNKNOWN), ("p0", Priority.UNKNOWN), ("P0", Priority.UNKNOWN), ("00", Priority.UNKNOWN),
    ("1", Priority.HIGHEST), ("P1", Priority.HIGHEST), ("urgent", Priority.HIGHEST), ("high", Priority.HIGH),
    ("Showstopper", "Showstopper"),
])
def test_the_shared_mapper(sent: str | None, stored: object) -> None:
    assert map_priority(sent) == stored
    assert ValueMapper().map_priority(sent) == stored


@pytest.mark.parametrize(("option", "stored"), [
    ("None", "UNKNOWN"), ("No priority", "UNKNOWN"), ("P0", "UNKNOWN"), ("High", "HIGH"), ("Someday", "Someday"),
])
def test_github_issue_priority_field(option: str, stored: str) -> None:
    values = [{"issue_field_name": "Priority", "single_select_option": {"name": option}}]
    assert _priority_from_issue_field_values(values) == stored


def test_github_issue_without_a_priority_field_stores_none() -> None:
    assert _priority_from_issue_field_values([]) is None
    assert _priority_from_issue_field_values(None) is None


@pytest.mark.parametrize(("written", "stored"), [("none", Priority.UNKNOWN), ("P0", Priority.UNKNOWN), ("High", Priority.HIGH)])
def test_demo_ticket_header_priority(written: str, stored: Priority) -> None:
    assert ticket_fields({"body": f"**Priority:** {written}"})["priority"] == stored


def test_demo_ticket_without_a_priority_header_stores_none() -> None:
    assert "priority" not in ticket_fields({"body": "**Status:** Open"})
