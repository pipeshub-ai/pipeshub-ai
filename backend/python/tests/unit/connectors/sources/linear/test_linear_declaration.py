"""What the Linear connector declares about the records it writes."""

from __future__ import annotations

from types import SimpleNamespace

from app.connectors.core.interfaces.connector.declaration import (
    LinkDirection,
    MembershipKind,
    parse_declaration,
)
from app.connectors.sources.linear.connector import LinearConnector
from app.connectors.sources.linear.declaration import LINEAR_DECLARATION


def test_the_declaration_is_valid_and_reads_back_whole() -> None:
    assert parse_declaration(LINEAR_DECLARATION.validate()) == LINEAR_DECLARATION


def test_issues_have_no_reporter_and_point_to_the_creator() -> None:
    ticket = LINEAR_DECLARATION.record_type("TICKET")
    assert ticket is not None
    assert {r.role for r in ticket.roles if r.applicable} == {"ASSIGNED_TO", "CREATED_BY"}
    reporter = ticket.role("REPORTED_BY")
    assert reporter is not None and not reporter.applicable and reporter.closest == "CREATED_BY"


def test_points_come_from_the_estimate() -> None:
    points = LINEAR_DECLARATION.record_type("TICKET").field("points")  # type: ignore[union-attr]
    assert points is not None and [s.id for s in points.derived_from] == ["estimate"]


def test_sub_issues_hang_under_the_parent_and_projects_link_to_their_issues() -> None:
    ticket, project = LINEAR_DECLARATION.record_type("TICKET"), LINEAR_DECLARATION.record_type("PROJECT")
    assert ticket.membership.kind is MembershipKind.PARENT_CHILD  # type: ignore[union-attr]
    assert (project.membership.kind, project.membership.target, project.membership.direction) == (  # type: ignore[union-attr]
        MembershipKind.LINK, "LINKED_TO", LinkDirection.OUT,
    )


def test_cycle_membership_and_no_value_tokens_are_not_declared_yet() -> None:
    # The connector does not yet write a cycle's issues where a membership could name them, nor store "no priority" as
    # no value; declaring either now would describe something the records do not hold.
    assert LINEAR_DECLARATION.record_type("ITERATION") is None
    assert all(not f.no_value for t in LINEAR_DECLARATION.record_types for f in t.fields)
    assert LINEAR_DECLARATION.version == 1


def test_the_connector_returns_its_declaration() -> None:
    assert LinearConnector.connector_declaration(SimpleNamespace()) is LINEAR_DECLARATION
