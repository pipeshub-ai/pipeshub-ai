"""``{"person": {"role": role, "missing": true}}``: records nobody holds the role
on (unassigned tickets). Nobody is a fact only on a record whose connector
writes the role for its record type; any other record is unknown for the
condition, never a match. The scan drops records with an edge of the role.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops.record_query import render
from app.config.constants.arangodb import Connectors
from app.modules.retrieval.record_query import engine, policy
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from tests.unit.modules.retrieval.record_query_conformance.graph import (
    Node,
    WorkGraph,
    context,
)

ASSIGNED, REPORTED = "ASSIGNED_TO", "REPORTED_BY"


@pytest.fixture(autouse=True)
def _no_wait_for_a_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "ROLE_CHECK_WAIT_SECONDS", 0.0)


UNASSIGNED = {"person": {"role": "assignee", "missing": True}}


def tracker(*, known: bool = True) -> WorkGraph:
    g = WorkGraph()
    g.add(Node("T1", "Assigned", people=[(ASSIGNED, "ann"), (REPORTED, "bob")]))
    g.add(Node("T2", "Unassigned", people=[(REPORTED, "bob")]))
    g.add(Node("T3", "Unassigned, open", people=[]))
    g.add(Node("T4", "Hidden and unassigned", people=[]), readable=False)
    g.add(Node("F1", "attachment.pdf", record_type="FILE", state=None))
    if known:
        g.carriers["tracker"] = frozenset({f"TICKET:{ASSIGNED}", f"TICKET:{REPORTED}"})
    return g


async def ask(g: WorkGraph, where: list[dict[str, Any]], **kw: Any) -> tuple[RecordQuery, Any]:  # noqa: ANN401
    q = RecordQuery.model_validate({"where": where, "limit": 50, **kw})
    return q, await run_record_query(g, context("tracker"), q)


def ids(result: Any) -> set[str]:  # noqa: ANN401
    return {r["record_id"] for r in result.rows}


async def test_unassigned_tickets_are_counted_exactly() -> None:
    q, result = await ask(tracker(), [UNASSIGNED, {"field": "record_type", "in": ["TICKET"]}])
    assert (result.total, ids(result)) == (2, {"T2", "T3"})
    assert "Total: 2 matching records you can open (exact)" in render(q, result)


async def test_a_record_type_the_connector_writes_no_assignee_for_is_unknown_never_a_match() -> None:
    q, result = await ask(tracker(), [UNASSIGNED])
    assert ids(result) == {"T2", "T3"} and result.unknown == {"assignee": 1}
    assert policy.ROLE_NOT_WRITTEN.format(n=1, role="assignee") in render(q, result)


async def test_the_first_question_waits_for_the_check_it_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    g = tracker(known=False)

    async def backfill(org_id: str, app_id: str, *, limit: int = 500) -> bool:
        g.carriers[app_id] = frozenset({f"TICKET:{ASSIGNED}"})
        return True

    monkeypatch.setattr(engine, "ROLE_CHECK_WAIT_SECONDS", 5.0)
    monkeypatch.setattr(g, "backfill_role_carriers", backfill)
    q, result = await ask(g, [UNASSIGNED])
    assert ids(result) == {"T2", "T3"} and not result.roles_unchecked
    assert "Total: 2 matching records you can open (exact)" in render(q, result)


async def test_a_connector_whose_roles_are_not_known_yet_decides_nothing() -> None:
    q, result = await ask(tracker(known=False), [UNASSIGNED])
    # The assigned ticket is a known miss either way; the rest are undecided.
    assert result.total == 0 and result.unknown == {"assignee": 3} == result.roles_unchecked
    text = render(q, result)
    assert policy.ROLE_NOT_CHECKED.format(n=3, role="assignee") in text and "Not counted" not in text


async def test_a_chat_message_with_no_linked_author_is_not_said_to_wait_for_the_check() -> None:
    """A writer of a Slack message can lack an edge whatever the check finds, so asking again would not help."""
    g = WorkGraph()
    g.add(Node("M1", "M1", record_type="MESSAGE", connector_id="slack", connector_name=Connectors.SLACK.value), readable=True)
    g.add(Node("T1", "T1", record_type="TICKET"), readable=True)
    g.carriers = {}
    nobody = {"person": {"role": "author", "missing": True}}
    q, result = await ask(g, [nobody])
    assert result.unknown == {"author": 2} and result.roles_unchecked == {"author": 1}  # the ticket alone waits
    text = render(q, result)
    assert policy.ROLE_NOT_CHECKED.format(n=1, role="author") in text and policy.ROLE_NOT_WRITTEN.format(n=1, role="author") in text
    q, result = await ask(g, [nobody, {"field": "record_type", "in": ["MESSAGE"]}])
    assert result.unknown == {"author": 1} and not result.roles_unchecked
    text = render(q, result)
    assert "Not checked yet" not in text and policy.ROLES_STILL_CHECKED not in text and policy.ROLES_NOT_JUDGED in text


async def test_a_message_from_a_source_that_names_one_author_waits_for_the_check_as_a_ticket_does() -> None:
    """Only the Slack connectors hold writers an edge can miss; another source's message names its one author."""
    g = WorkGraph()
    g.add(Node("M1", "M1", record_type="MESSAGE"), readable=True)
    g.carriers = {}
    _, result = await ask(g, [{"person": {"role": "author", "missing": True}}])
    assert result.unknown == {"author": 1} == result.roles_unchecked


async def test_two_roles_are_said_in_the_same_order_every_time() -> None:
    q, result = await ask(tracker(known=False), [UNASSIGNED, {"person": {"role": "reporter", "missing": True}}])
    assert result.roles_unchecked == {"assignee": 2, "reporter": 2}  # the ticket nobody is named on, and the file
    said = [policy.ROLE_NOT_CHECKED.format(n=2, role=role) for role in ("assignee", "reporter")]
    for order in (("assignee", "reporter"), ("reporter", "assignee")):  # as a set of names may give them
        again = result.model_copy(update={"unknown": {role: result.unknown[role] for role in order}})
        assert [line for line in render(q, again).splitlines() if line.startswith("Not checked yet")] == said


async def test_a_zero_beside_records_nobody_could_judge_is_not_called_exact() -> None:
    q, result = await ask(tracker(), [UNASSIGNED, {"field": "record_type", "in": ["FILE"]}])
    assert result.total == 0 and result.unknown == {"assignee": 1} and not result.roles_unchecked
    text = render(q, result)
    assert f"Total: 0 matching records you can open ({policy.ROLES_NOT_JUDGED})" in text
    assert policy.ROLE_NOT_WRITTEN.format(n=1, role="assignee") in text and "(exact)" not in text


GITHUB, UNLISTED = Connectors.GITHUB_TEAMS.value, "TRACKER"


def nobody_yet(connector: str = GITHUB, **known: frozenset[str]) -> WorkGraph:
    """A source where nobody is linked: two issues and a pull request of nobody, one of each the asker cannot open, a file,
    an issue and a pull request whose assignee the source names and the connector could not link, and an issue whose node
    was not written."""
    g = WorkGraph()
    for key, kind, readable, states in (
        ("T1", "TICKET", True, False), ("T2", "TICKET", True, False), ("T3", "TICKET", False, False), ("T4", "TICKET", True, True),
        ("P1", "PULL_REQUEST", True, False), ("P2", "PULL_REQUEST", False, False), ("P3", "PULL_REQUEST", True, True),
        ("F1", "FILE", True, None), ("T5", "TICKET", True, None),
    ):
        g.add(Node(key, key, record_type=kind, connector_name=connector, states_assignee=states), readable=readable)
    g.carriers = dict(known)
    return g


@pytest.mark.parametrize("known", [
    {}, {"tracker": frozenset()}, {"tracker": frozenset({f"TICKET:{ASSIGNED}", f"PULL_REQUEST:{ASSIGNED}"})},
], ids=["not checked yet", "checked, and no record has one", "checked, and others have one"])
async def test_a_source_that_tells_of_every_assignee_has_issues_and_pull_requests_without_one(known: dict[str, frozenset[str]]) -> None:
    q, result = await ask(nobody_yet(**known), [UNASSIGNED])
    # The issue whose node was not written says nothing itself: only that others of its type are linked decides it, as before.
    others_linked = f"TICKET:{ASSIGNED}" in known.get("tracker", ())
    assert ids(result) == {"T1", "T2", "P1"} | ({"T5"} if others_linked else set())
    # The file: nothing says that one with no such link has no assignee.
    assert result.unknown == {"assignee": 1 if others_linked else 2}
    # Before the check either may still turn out to be of a kind that has one.
    exact = f"Total: {result.total} matching records you can open (exact)"
    assert (exact in render(q, result)) is bool(known)
    _, result = await ask(nobody_yet(**known), [{"person": {"role": "assignee", "missing": False}}])
    assert ids(result) == {"T4", "P3"}


async def test_a_source_on_no_list_is_read_from_its_records_as_before() -> None:
    _, result = await ask(nobody_yet(UNLISTED), [UNASSIGNED])
    assert result.total == 0 and result.unknown == {"assignee": 5}


async def test_a_role_the_source_does_not_link_stays_unknown() -> None:
    _, result = await ask(nobody_yet(), [{"person": {"role": "owner", "missing": True}}])
    assert result.total == 0 and result.unknown == {"owner": 7}


async def test_someone_holds_it_is_the_complement_over_records_that_carry_the_role() -> None:
    _, result = await ask(tracker(), [{"person": {"role": "assignee", "missing": False}}])
    assert ids(result) == {"T1"} and result.unknown == {"assignee": 1}


async def test_negated_and_nested_it_reads_the_same_way() -> None:
    _, result = await ask(tracker(), [{"field": "record_type", "in": ["TICKET"]}, {"not": UNASSIGNED}])
    assert ids(result) == {"T1"}
    _, result = await ask(tracker(), [{"any_of": [UNASSIGNED, {"field": "state_category", "in": ["done"]}]},
                                      {"field": "record_type", "in": ["TICKET"]}])
    assert ids(result) == {"T2", "T3"}


async def test_unassigned_still_counts_when_the_request_shows_no_people() -> None:
    g = tracker()
    q = RecordQuery.model_validate({"where": [UNASSIGNED, {"field": "record_type", "in": ["TICKET"]}], "limit": 50})
    result = await run_record_query(g, context("tracker"), q, people_and_companies=False)
    assert ids(result) == {"T2", "T3"}
    assert all(not r.get("people") for r in result.rows)


def test_the_scan_drops_records_with_an_edge_of_the_role_and_reads_every_edge_of_it() -> None:
    pushed = pushdown(RecordQuery.model_validate({"where": [UNASSIGNED]}))
    assert pushed["role_missing"] == [[ASSIGNED]]
    assert pushed["facts"]["person_edges"] == [ASSIGNED]
    nested = pushdown(RecordQuery.model_validate({"where": [{"not": UNASSIGNED}]}))
    assert "role_missing" not in nested


@pytest.mark.parametrize("person", [
    {"missing": True},
    {"role": "assignee", "missing": True, "name": "ann"},
    {"role": "assignee", "missing": True, "ids": ["ann"]},
])
def test_missing_needs_a_role_and_no_one_named(person: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        RecordQuery.model_validate({"where": [{"person": person}]})


@pytest.mark.parametrize("dialect", ["cypher", "aql", "sql"])
def test_every_dialect_builds_the_role_prune_as_a_key_fragment(dialect: str) -> None:
    from app.services.graph_db.common import record_query_fragments as fragments

    builder = fragments.fragments_for(fragments.Dialect(dialect))
    text = builder.role_missing("rec", "$9" if dialect == "sql" else "edges", "$2" if dialect == "sql" else "org_id")
    assert "edgeType" in text and builder.KINDS["role_missing"] is fragments.FragmentKind.KEYS
