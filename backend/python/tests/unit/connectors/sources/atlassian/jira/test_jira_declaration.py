"""What a Jira site's connector declares: the roles and memberships it writes, and its own story point fields."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.connectors.core.interfaces.connector.declaration import (
    MembershipKind,
    PropertyKey,
    parse_declaration,
)
from app.connectors.sources.atlassian.jira.declaration import jira_declaration
from app.connectors.sources.atlassian.jira.work_fields import (
    WorkFieldIds,
    work_field_ids,
)
from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
from app.connectors.sources.atlassian.jira_data_center.connector import (
    JiraDataCenterConnector,
)

SPRINT_SCHEMA = "com.pyxis.greenhopper.jira:gh-sprint"
FLOAT_SCHEMA = "com.atlassian.jira.plugin.system.customfieldtypes:float"
ESTIMATE_SCHEMA = "com.pyxis.greenhopper.jira:jsw-story-points"


def field(field_id: str, name: str, custom: str | None) -> dict:
    schema = {"type": "number", **({"custom": custom} if custom else {})}
    return {"id": field_id, "name": name, "custom": bool(custom), "schema": schema}


SITE_A = work_field_ids([
    field("customfield_10020", "Sprint", SPRINT_SCHEMA),
    field("customfield_10016", "Story point estimate", ESTIMATE_SCHEMA),
])
SITE_B = work_field_ids([
    field("customfield_10104", "Sprint", SPRINT_SCHEMA),
    field("customfield_10106", "Story Points", FLOAT_SCHEMA),
    field("customfield_10107", "Story point estimate", ESTIMATE_SCHEMA),
])


def test_nothing_is_declared_before_the_site_s_field_list_is_read() -> None:
    assert jira_declaration(None) is None


def test_the_declaration_is_valid_and_reads_back_whole() -> None:
    declaration = jira_declaration(SITE_A)
    assert declaration is not None
    assert parse_declaration(declaration.validate()) == declaration


def test_two_sites_of_one_type_declare_their_own_story_point_fields() -> None:
    a, b = jira_declaration(SITE_A), jira_declaration(SITE_B)
    assert a is not None and b is not None
    points_a = a.record_type("TICKET").field("points")  # type: ignore[union-attr]
    points_b = b.record_type("TICKET").field("points")  # type: ignore[union-attr]
    assert [(s.id, s.label) for s in points_a.derived_from] == [("customfield_10016", "Story point estimate")]  # type: ignore[union-attr]
    # In the order the sync reads them: the first filled one is the value stored.
    assert [s.id for s in points_b.derived_from] == ["customfield_10106", "customfield_10107"]  # type: ignore[union-attr]
    assert a.to_json() != b.to_json()


def test_a_site_with_no_story_point_field_declares_no_source_for_points() -> None:
    declaration = jira_declaration(WorkFieldIds(sprint=("customfield_1",)))
    assert declaration is not None
    assert declaration.record_type("TICKET").field("points") is None  # type: ignore[union-attr]


def test_tickets_carry_assignee_reporter_and_creator_and_hold_children_by_parent() -> None:
    ticket = jira_declaration(SITE_A).record_type("TICKET")  # type: ignore[union-attr]
    assert ticket is not None
    assert {r.role for r in ticket.roles if r.applicable} == {"ASSIGNED_TO", "REPORTED_BY", "CREATED_BY"}
    assert ticket.membership is not None and ticket.membership.kind is MembershipKind.PARENT_CHILD


@pytest.mark.parametrize(("record_type", "stored", "key"), [
    ("ITERATION", "iterationIds", PropertyKey.EXTERNAL_ID),
    ("RELEASE", "fixVersions", PropertyKey.NAME),
])
def test_sprints_and_releases_hold_members_in_a_ticket_property(record_type: str, stored: str, key: PropertyKey) -> None:
    membership = jira_declaration(SITE_A).record_type(record_type).membership  # type: ignore[union-attr]
    assert membership is not None
    assert (membership.kind, membership.target, membership.key) == (MembershipKind.PROPERTY, stored, key)


def test_this_mapping_is_version_one_and_every_part_dates_from_it() -> None:
    declaration = jira_declaration(SITE_B)
    assert declaration is not None and declaration.version == 1
    for t in declaration.record_types:
        assert all(p.since == 1 for p in (*t.roles, *t.fields))
        assert t.membership is None or t.membership.since == 1


def test_the_site_s_field_names_are_kept_with_the_ids() -> None:
    assert SITE_B.name_of("customfield_10106") == "Story Points"
    assert SITE_B.name_of("customfield_99") is None


@pytest.mark.parametrize("cls", [JiraConnector, JiraDataCenterConnector])
def test_both_jira_connectors_declare_from_the_ids_they_read(cls: type) -> None:
    assert cls.connector_declaration(SimpleNamespace(_work_field_ids=None)) is None
    assert cls.connector_declaration(SimpleNamespace(_work_field_ids=SITE_A)) == jira_declaration(SITE_A)
