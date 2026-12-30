"""What a Jira site's connector declares: the roles and memberships it writes, and its own story point fields."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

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


SITE_A_FIELDS = [
    field("customfield_10020", "Sprint", SPRINT_SCHEMA),
    field("customfield_10016", "Story point estimate", ESTIMATE_SCHEMA),
]


def _discovering(
    cls: type, status: int, payload: object = SITE_A_FIELDS, ids: WorkFieldIds | None = None,
) -> SimpleNamespace:
    """The parts of a Jira connector that reading the field list touches; the HTTP call answers ``status``."""
    response = SimpleNamespace(status=status, payload=payload)
    fake = SimpleNamespace(
        logger=logging.getLogger("jira-declaration-test"), _work_field_ids=ids,
        publish_declaration=AsyncMock(return_value=True), _safe_json_parse=lambda r, _ctx: r.payload,
        _call_with_retry=AsyncMock(return_value=response),
        _get_fresh_datasource=AsyncMock(return_value=SimpleNamespace(get_fields_v2=AsyncMock(return_value=response))),
    )
    fake._note_work_field_ids = lambda fields_list: cls._note_work_field_ids(fake, fields_list)
    return fake


@pytest.mark.parametrize("cls", [JiraConnector, JiraDataCenterConnector])
async def test_reading_the_field_list_stores_the_declaration_it_now_implies(cls: type) -> None:
    # A reindex reads the list without a sync start; the declaration must name the fields its points come from.
    fake = _discovering(cls, 200)
    await cls._discover_work_field_ids(fake)
    assert fake._work_field_ids == SITE_A
    fake.publish_declaration.assert_awaited_once()


@pytest.mark.parametrize("cls", [JiraConnector, JiraDataCenterConnector])
async def test_a_field_list_that_could_not_be_read_stores_nothing(cls: type) -> None:
    fake = _discovering(cls, 503)
    await cls._discover_work_field_ids(fake)
    assert fake._work_field_ids is None
    fake.publish_declaration.assert_not_awaited()


@pytest.mark.parametrize("cls", [JiraConnector, JiraDataCenterConnector])
@pytest.mark.parametrize("payload", [[None], [*SITE_A_FIELDS, "customfield_10016"]])
async def test_a_field_list_with_a_row_that_is_not_an_object_keeps_the_ids_and_declaration(
    cls: type, payload: list[object],
) -> None:
    # Such a list does not say the site has no story point field; published, it would drop points from the declaration.
    fake = _discovering(cls, 200, payload, ids=SITE_B)
    await cls._discover_work_field_ids(fake)
    assert fake._work_field_ids == SITE_B
    fake.publish_declaration.assert_not_awaited()


@pytest.mark.parametrize("cls", [JiraConnector, JiraDataCenterConnector])
async def test_an_empty_field_list_is_read_and_declared(cls: type) -> None:
    fake = _discovering(cls, 200, [], ids=SITE_B)
    await cls._discover_work_field_ids(fake)
    assert fake._work_field_ids == WorkFieldIds()
    fake.publish_declaration.assert_awaited_once()
