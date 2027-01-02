"""``find_records`` says what a figure leaves out and why a call finds nothing, asked through the tool over an in-memory
graph (``record_query_conformance/graph.py``) with the real engine and access check.

Every answer is also asked in a world without the records the asker cannot open: it must be the same to the letter."""

from __future__ import annotations

import copy
import json
import re
import uuid
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.knowledge_graph.ops import people as people_op
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.actions.knowledge_graph.ops.entity_filters import remember_record_groups
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.connectors.utils.value_mapper import ValueMapper
from app.models.content_state import ContentState
from app.modules.retrieval.record_fields import FIELDS, VALUE_ALIASES
from app.modules.retrieval.record_query import engine, policy
from app.modules.retrieval.record_query.model import day_start_ms
from app.utils.chat_helpers import RecordIdShortener
from tests.unit.modules.retrieval.record_query_conformance.graph import (
    Node,
    WorkGraph,
    context,
)

if TYPE_CHECKING:
    from app.services.graph_db.common.record_query_rows import RecordCandidates

ASSIGNED = "ASSIGNED_TO"
MEMBERS = {"ann": "Ann Lee", "bob": "Bob Ray"}


# People no member list shows: only records name them.
OUTSIDERS = {"max": "Max Raymond"}


@dataclass
class Graph(WorkGraph):
    """The graph with the organisation's members beside its records, and what a ticket holds besides its state."""

    ticket: dict[str, dict[str, Any]] = dataclass_field(default_factory=dict)
    project: dict[str, dict[str, Any]] = dataclass_field(default_factory=dict)
    # Record id -> the group it names; one in none is left out here.
    groups: dict[str, str] = dataclass_field(default_factory=dict)

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        found = await super().get_record_query_candidates(org_id, **kw)
        within = kw["pushdown"].get("containers", [])
        return replace(found, keys=[k for k in found.keys if all(self.groups.get(k.id) in named for named in within)])

    def _row(self, node: Node, *, parents: bool) -> dict[str, Any]:
        row = super()._row(node, parents=parents)
        return {**row, "ticket": row["ticket"] and {**row["ticket"], **self.ticket.get(node.id, {})},
                "project": row["project"] and {**row["project"], **self.project.get(node.id, {})}}

    async def get_person_nodes(self, org_id: str, ids: list[str], *, limit: int = 200) -> list[dict[str, Any]]:
        return [{"id": i, "collection": "users", "name": MEMBERS[i], "email": f"{i}@acme.example"} for i in ids if i in MEMBERS]

    @staticmethod
    def _named(people: dict[str, str], query: str) -> list[dict[str, Any]]:
        return [{"id": i, "fullName": n, "email": f"{i}@acme.example"} for i, n in people.items()
                if query.lower() in (n.lower(), f"{i}@acme.example")]

    async def find_users(self, org_id: str, query: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return self._named(MEMBERS, query)

    async def find_people(self, org_id: str, query: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return self._named({i: n for i, n in OUTSIDERS.items() if any(i == p for node in self.nodes.values() for _, p in node.people)}, query)

    async def get_organization_users(self, org_id: str, *, search: str, match_email: bool, **_: Any) -> tuple[list[dict[str, Any]], int]:  # noqa: ANN401
        found = [{"name": n, "email": f"{i}@acme.example"} for i, n in MEMBERS.items()
                 if search.lower() in (f"{n} {i}@acme.example" if match_email else n).lower()]
        return found, len(found)


async def readable_offsets(graph: Graph, _context: Any, people: Any, *, edge_types: Any, **_: Any) -> list[int | None]:  # noqa: ANN401
    """As the probe answers: a person is found by a record the asker can open and by nothing else."""
    return [0 if any(n.id in graph.readable and e in edge_types and i in {node_id for _, node_id in ids}
                     for n in graph.nodes.values() for e, i in n.people) else None for ids in people]


class Asker:
    """The tool as one person asks it over ``graph``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **state: Any) -> None:  # noqa: ANN401
        monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
        self.access = AsyncMock(return_value=context("tracker"))
        monkeypatch.setattr(op, "load_entity_access_context", self.access)
        monkeypatch.setattr(people_op, "readable_person_offsets", readable_offsets)
        self.state = {
            KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True), **state,
        }

    async def once(self, graph: Graph, **args: Any) -> tuple[bool, str]:  # noqa: ANN401
        return await op.execute_find_records({**self.state, "graph_provider": graph}, **copy.deepcopy(args))

    async def __call__(self, graph: Graph, *where: dict[str, Any], **args: Any) -> str:  # noqa: ANN401
        """The answer, which must not change by a letter when what the asker cannot open is not there at all."""
        ok, text = await self.once(graph, where=list(where), **args)
        assert (ok, text) == await self.once(without_hidden(graph), where=list(where), **args)
        return text


def without_hidden(graph: Graph) -> Graph:
    left = copy.deepcopy(graph)
    left.nodes = {i: n for i, n in left.nodes.items() if i in left.readable}
    left.children = [(p, c) for p, c in left.children if {p, c} <= left.nodes.keys()]
    left.links = [(a, b, r) for a, b, r in left.links if {a, b} <= left.nodes.keys()]
    return left


@pytest.fixture
def ask(monkeypatch: pytest.MonkeyPatch) -> Asker:
    return Asker(monkeypatch)


def field(name: str, *values: str) -> dict[str, Any]:
    return {"field": name, "in": list(values)}


class TestOpenIsMoreThanTheStateOpen:
    """People call all that is not done "open"; a source that tells whether work has started stores nothing as ``open``."""

    @staticmethod
    def tracker(*, stored_open: int = 0) -> Graph:
        g = Graph()
        for state, n in (("not_started", 3), ("in_progress", 2), ("done", 4), ("open", stored_open)):
            for i in range(n):
                g.add(Node(f"{state}-{i}", f"{state} {i}", state=state, people=[(ASSIGNED, "ann" if i else "bob")]))
        g.add(Node("hidden", "not for the asker", state="not_started", people=[(ASSIGNED, "ann")]), readable=False)
        return g

    async def test_open_alone_says_how_many_are_in_the_other_two_states(self, ask: Asker) -> None:
        lines = (await ask(self.tracker(), field("state_category", "open"), limit=0)).splitlines()
        assert lines[1] == "Total: 0 matching records you can open (exact)"
        assert lines[2] == policy.OPEN_LEFT_OUT.format(counts="3 not_started, 2 in_progress")

    async def test_a_total_that_is_not_zero_says_it_too(self, ask: Asker) -> None:
        text = await ask(self.tracker(stored_open=5), field("state_category", "open", "in_progress"))
        assert text.splitlines()[:2] == ["Total: 7 matching records you can open (exact)",
                                         policy.OPEN_LEFT_OUT.format(counts="3 not_started")]

    async def test_the_two_that_other_trackers_use_leave_out_what_is_only_open(self, ask: Asker) -> None:
        text = await ask(self.tracker(stored_open=5), field("state_category", "not_started", "in_progress"))
        assert policy.OPEN_LEFT_OUT.format(counts="5 open") in text.splitlines()

    async def test_the_count_keeps_to_the_other_conditions(self, ask: Asker) -> None:
        text = await ask(self.tracker(), field("state_category", "open"), {"person": {"role": "assignee", "ids": ["bob"]}})
        assert policy.OPEN_LEFT_OUT.format(counts="1 in_progress, 1 not_started") in text.splitlines()

    async def test_every_state_left_out_is_named_however_few_groups_the_question_asks_for(self, ask: Asker) -> None:
        text = await ask(self.tracker(stored_open=5), field("state_category", "open"), group_by={"person_role": "assignee"}, top=1)
        assert policy.OPEN_LEFT_OUT.format(counts="3 not_started, 2 in_progress") in text.splitlines()

    @pytest.mark.parametrize(("also", "asked", "left"), [
        ([], {}, 3), ([], {"describe": ["content_state"]}, 4), ([], {"group_by": {"field": "content_state"}}, 4),
        ([{"field": "content_state", "in": [ContentState.ARCHIVED.value]}], {}, 1),
    ])
    async def test_archived_records_are_in_it_when_the_question_counts_them(
        self, ask: Asker, also: list[dict[str, Any]], asked: dict[str, Any], left: int,
    ) -> None:
        g = self.tracker(stored_open=5)
        for name, readable in (("old", True), ("old, not for the asker", False)):
            g.add(Node(name, name, state="not_started", content_state=ContentState.ARCHIVED.value), readable=readable)
        text = await ask(g, field("state_category", "open", "in_progress"), *also, **asked)
        assert policy.OPEN_LEFT_OUT.format(counts=f"{left} not_started") in text.splitlines()

    @pytest.mark.parametrize("states", [
        ("not_started", "in_progress", "open"), ("in_progress",), ("not_started",), ("done", "cancelled"),
    ])
    async def test_a_question_that_means_what_it_names_reads_the_store_once_and_says_nothing(
        self, ask: Asker, states: tuple[str, ...],
    ) -> None:
        g = self.tracker(stored_open=5)
        _, text = await ask.once(g, where=[field("state_category", *states)])
        assert "Left out" not in text and g.calls.count("scan") == 1

    async def test_nothing_left_out_is_not_said(self, ask: Asker) -> None:
        g = Graph()
        g.add(Node("o", "open", state="open"))
        g.add(Node("hidden", "not for the asker", state="not_started"), readable=False)
        assert "Left out" not in await ask(g, field("state_category", "open"))

    async def test_a_later_page_does_not_count_again(self, ask: Asker) -> None:
        g = self.tracker(stored_open=5)
        _, first = await ask.once(g, where=[field("state_category", "open")], limit=2)
        cursor = first.split('cursor="')[1].split('"')[0]
        g.calls.clear()
        _, second = await ask.once(g, where=[field("state_category", "open")], limit=2, cursor=cursor)
        assert "Records 3-4 of 5" in second and "Left out" not in second and g.calls.count("scan") == 1

    async def test_a_count_that_fails_leaves_the_answer_as_it_is(self, ask: Asker, monkeypatch: pytest.MonkeyPatch) -> None:
        g, scan, scans = self.tracker(stored_open=5), Graph.get_record_query_candidates, []

        async def second_fails(self: Graph, org_id: str, **kw: Any) -> Any:  # noqa: ANN401
            scans.append(1)
            if len(scans) > 1:
                raise RuntimeError("graph down")
            return await scan(self, org_id, **kw)

        monkeypatch.setattr(Graph, "get_record_query_candidates", second_fails)
        ok, text = await ask.once(g, where=[field("state_category", "open")])
        assert ok and len(scans) == 2 and text.startswith("Total: 5 matching") and "Left out" not in text

    def test_the_tool_says_what_open_means_in_everyday_words(self) -> None:
        assert 'everyday "open" (not done) is not_started, in_progress, open together' in op.work_guide()


class TestIssuesAreMoreThanTheTypeIssue:
    """People call every ticket an issue; a tracker stores ISSUE only for those without a type of their own."""

    @staticmethod
    def tracker(**types: int) -> Graph:
        g = Graph()
        for kind, n in (types or {"ISSUE": 2, "SUB_ISSUE": 4, "BUG": 1}).items():
            for i in range(n):
                g.add(Node(f"{kind}-{i}", f"{kind} {i}", item_type=kind, people=[(ASSIGNED, "ann" if i else "bob")]))
        g.add(Node("doc", "a page", record_type="CONFLUENCE_PAGE", state=None))
        g.add(Node("hidden", "not for the asker", item_type="BUG", people=[(ASSIGNED, "bob")]), readable=False)
        return g

    async def test_the_type_issue_alone_says_how_many_other_tickets_there_are(self, ask: Asker) -> None:
        lines = (await ask(self.tracker(), field("item_type", "ISSUE"), limit=0)).splitlines()
        assert lines[:2] == ["Total: 2 matching records you can open (exact)",
                             policy.ISSUES_LEFT_OUT.format(n=5, counts="4 SUB_ISSUE, 1 BUG")]

    @pytest.mark.parametrize(("named", "left", "counts"), [
        (("ISSUE", "SUB_ISSUE"), 1, "1 BUG"), (("issue", "sub_issue"), 1, "1 BUG"),
        (("ISSUE", "sub-issue"), 5, "4 SUB_ISSUE, 1 BUG"),  # a value no ticket holds as written: it matched no sub-issue
    ])
    async def test_naming_the_sub_issues_too_still_says_what_is_left_out(
        self, ask: Asker, named: tuple[str, ...], left: int, counts: str,
    ) -> None:
        text = await ask(self.tracker(), field("item_type", *named))
        assert policy.ISSUES_LEFT_OUT.format(n=left, counts=counts) in text.splitlines()

    async def test_the_count_keeps_to_the_other_conditions(self, ask: Asker) -> None:
        text = await ask(self.tracker(), field("item_type", "ISSUE"), {"person": {"role": "assignee", "ids": ["bob"]}})
        assert policy.ISSUES_LEFT_OUT.format(n=2, counts="1 BUG, 1 SUB_ISSUE") in text.splitlines()

    async def test_a_zero_says_it_too_and_counts_the_tickets_without_a_type(self, ask: Asker) -> None:
        g = self.tracker(TASK=2)
        g.add(Node("plain", "no type"))
        lines = (await ask(g, field("item_type", "ISSUE"), limit=0)).splitlines()
        assert lines[1:3] == ["Total: 0 matching records you can open (exact)",
                              policy.ISSUES_LEFT_OUT.format(n=3, counts="2 TASK, 1 of another or no type")]

    async def test_more_types_than_the_line_names_are_added_up(self, ask: Asker) -> None:
        g = self.tracker(ISSUE=1, SUB_ISSUE=6, FEATURE=5, BUG=4, TEST=3, TASK=2, STORY=1)
        text = await ask(g, field("item_type", "ISSUE"))
        counts = "6 SUB_ISSUE, 5 FEATURE, 4 BUG, 3 TEST, 3 of another or no type"
        assert policy.ISSUES_LEFT_OUT.format(n=21, counts=counts) in text.splitlines()

    async def test_it_stands_beside_the_states_left_out(self, ask: Asker) -> None:
        g = self.tracker()
        g.add(Node("new", "not started", item_type="ISSUE", state="not_started"))
        text = await ask(g, field("item_type", "ISSUE"), field("state_category", "open"))
        assert text.splitlines()[1:3] == [policy.OPEN_LEFT_OUT.format(counts="1 not_started"),
                                          policy.ISSUES_LEFT_OUT.format(n=5, counts="4 SUB_ISSUE, 1 BUG")]

    @pytest.mark.parametrize("types", [("BUG",), ("SUB_ISSUE",), ("ISSUE", "BUG"), ("STORY", "TASK")])
    async def test_a_question_about_certain_types_reads_the_store_once_and_says_nothing(
        self, ask: Asker, types: tuple[str, ...],
    ) -> None:
        g = self.tracker()
        _, text = await ask.once(g, where=[field("item_type", *types)])
        assert "Left out" not in text and g.calls.count("scan") == 1

    async def test_a_tracker_with_no_other_type_says_nothing(self, ask: Asker) -> None:
        assert "Left out" not in await ask(self.tracker(ISSUE=3), field("item_type", "ISSUE"))

    async def test_cases_of_the_type_are_not_taken_from_the_tickets_left_out(self, ask: Asker) -> None:
        g = self.tracker(ISSUE=1, BUG=1)
        for n, kind in enumerate(("ISSUE", "ISSUE", "BUG")):
            g.add(Node(f"case-{n}", "from a help desk", record_type="CASE", item_type=kind))
        lines = (await ask(g, field("item_type", "ISSUE"), limit=0)).splitlines()
        assert lines[:2] == ["Total: 3 matching records you can open (exact)",
                             policy.ISSUES_LEFT_OUT.format(n=1, counts="1 BUG")]

    @pytest.mark.parametrize(("done", "n", "said"), [(1, 1, "1 BUG; 2 could not be judged"), (0, 0, "2 could not be judged")])
    async def test_tickets_of_other_types_that_nobody_can_judge_are_said(self, ask: Asker, done: int, n: int, said: str) -> None:
        g = Graph()
        g.add(Node("issue", "done", item_type="ISSUE", state="done"))
        for i in range(done):
            g.add(Node(f"bug-{i}", "done", item_type="BUG", state="done"))
        for i in range(2):
            g.add(Node(f"unknown-{i}", "in no known state", item_type="BUG", state=None))
        lines = (await ask(g, field("item_type", "ISSUE"), field("state_category", "done"))).splitlines()
        assert lines[:2] == ["Total: 1 matching records you can open (exact)", policy.ISSUES_LEFT_OUT.format(n=n, counts=said)]

    async def test_asking_as_the_line_says_counts_the_tickets_and_nothing_else(self, ask: Asker) -> None:
        assert "ask for record_type TICKET without item_type" in policy.ISSUES_LEFT_OUT
        text = await ask(self.tracker(), field("record_type", "TICKET"))
        assert text.startswith("Total: 7 matching") and "Left out" not in text  # not the page

    async def test_a_second_count_that_stops_early_is_not_said(self, ask: Asker, monkeypatch: pytest.MonkeyPatch) -> None:
        run, results = op.run_record_query, []

        async def second_stops(*a: Any, **kw: Any) -> Any:  # noqa: ANN401
            results.append(await run(*a, **kw, **({"scan_cap": 2} if results else {})))
            return results[-1]

        monkeypatch.setattr(op, "run_record_query", second_stops)
        _, text = await ask.once(self.tracker(), where=[field("item_type", "ISSUE")])
        assert [r.approximate for r in results] == [False, True] and results[1].total
        assert text.startswith("Total: 2 matching") and "Left out" not in text


def uid(name: str) -> str:
    """The id of the record or container ``name``, as every writer gives one."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


def takes_ids(name: str, value: str) -> dict[str, Any]:
    """The condition ``name``, which takes ids, given ``value``."""
    return {"container": {"field": "container", "in": [value]}, "parent": {"field": "parent", "in": [value]},
            "inside": {"inside": {"id": value}}, "linked_to": {"linked_to": {"ids": [value]}},
            "attached_to": {"attached_to": {"ids": [value]}}}[name]


class TestANameWhereAnIdIsNeeded:
    """It matches nothing, so the count would say "0 (exact)" of a project that holds forty tickets."""

    @staticmethod
    def project() -> Graph:
        g = Graph()
        epic = g.add(Node(uid("ENG-1"), "Apollo"))
        g.add(Node(uid("ENG-2"), "Sub-task"), parent=epic.id)
        return g

    @pytest.mark.parametrize("value", [
        "Apollo", "No such project", "ENG", "ENG-1", "https://acme.example/browse/ENG-1", "R7", uid("a source's own id").replace("-", ""),
    ])
    @pytest.mark.parametrize("name", ["parent", "inside", "linked_to", "attached_to"])
    async def test_a_condition_on_records_says_where_to_find_the_id_whatever_the_name(self, ask: Asker, name: str, value: str) -> None:
        g = self.project()
        assert await ask(g, takes_ids(name, value)) == policy.RECORDS_TAKE_IDS.format(condition=name)
        assert (await ask.once(g, where=[takes_ids(name, value)]))[0] is False and "scan" not in g.calls

    @pytest.mark.parametrize("value", ["Apollo", "No such project", "Apollo Mission Control 2026", "ENG"])
    async def test_a_container_by_its_name_says_where_to_find_the_id(self, ask: Asker, value: str) -> None:
        assert await ask(self.project(), takes_ids("container", value)) == policy.CONTAINER_TAKES_IDS

    async def test_one_name_among_ids_is_refused_too(self, ask: Asker) -> None:
        assert await ask(self.project(), field("container", uid("team"), "Apollo")) == policy.CONTAINER_TAKES_IDS

    @pytest.mark.parametrize("name", ["container", "parent", "inside", "linked_to", "attached_to"])
    async def test_an_id_is_asked_for_and_one_that_names_nothing_is_an_exact_zero(self, ask: Asker, name: str) -> None:
        g = Graph()
        g.add(Node(uid("hidden"), "not for the asker"), readable=False)
        said = [await ask(g, {"field": "record_type", "in": ["CASE"]}, takes_ids(name, i)) for i in (uid("hidden"), uid("nowhere"))]
        assert all("Total: 0 matching records you can open (exact)" in text.splitlines() for text in said)
        assert said[0].replace(uid("hidden"), "ID") == said[1].replace(uid("nowhere"), "ID")

    async def test_the_children_of_a_record_by_its_id_are_counted(self, ask: Asker) -> None:
        text = await ask(self.project(), takes_ids("parent", uid("ENG-1")))
        assert text.startswith("Total: 1 matching records you can open (exact)")

    async def test_a_shortened_id_is_an_id_in_every_condition(self, monkeypatch: pytest.MonkeyPatch) -> None:
        shortener = RecordIdShortener()
        short = shortener.get_or_create_short_id(uid("team"))
        ask = Asker(monkeypatch, record_id_shortener=shortener)
        text = await ask(self.project(), field("container", short))
        assert f'"in":["{uid("team")}"]' in text and "takes ids" not in text
        assert await ask(self.project(), field("container", "R99")) == policy.CONTAINER_TAKES_IDS


class TestAContainersIdWhereARecordIsNeeded:
    """The id is right, so the model believes the "0 (exact)" of ``inside`` a team."""

    TEAM = uid("team")

    async def refused(self, ask: Asker, name: str) -> None:
        assert await ask(TestANameWhereAnIdIsNeeded.project(), takes_ids(name, self.TEAM)) == (
            policy.CONTAINER_NOT_A_RECORD.format(id=self.TEAM, condition=name))

    @pytest.mark.parametrize("name", ["inside", "parent"])
    async def test_one_the_asker_can_open_names_the_condition_to_use(self, ask: Asker, name: str) -> None:
        ask.access.return_value = replace(context("tracker"), record_group_ids=frozenset({self.TEAM}))
        await self.refused(ask, name)

    async def test_one_this_turn_listed_does_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        state: dict[str, Any] = {}
        remember_record_groups(state, [self.TEAM])
        await self.refused(Asker(monkeypatch, **state), "inside")

    @pytest.mark.parametrize("name", ["inside", "parent"])
    async def test_a_whole_source_is_counted_by_one_condition_alone(self, ask: Asker, name: str) -> None:
        ask.access.return_value = context("tracker", self.TEAM)
        said = await ask(TestANameWhereAnIdIsNeeded.project(), takes_ids(name, self.TEAM))
        assert said == policy.SOURCE_NOT_A_RECORD.format(id=self.TEAM, condition=name) and "record_group" not in said

    async def test_one_the_asker_cannot_open_reads_as_an_id_that_names_nothing(self, ask: Asker) -> None:
        g = TestANameWhereAnIdIsNeeded.project()
        hidden, nothing = [await ask(g, takes_ids("inside", i)) for i in (self.TEAM, uid("nowhere"))]
        assert hidden.replace(self.TEAM, "ID") == nothing.replace(uid("nowhere"), "ID") and "container" not in hidden


class TestAWholeSourceAsContainer:
    """A record names its group and never its source, and a file of a knowledge base is in no group: asked of the store, a source as
    container held "0 (exact)" records, and a listing and the refusal above sent the model there."""

    KB, TRACKER, PROJECT = uid("kb"), uid("tracker"), uid("project")

    @pytest.fixture(autouse=True)
    def _two_sources(self, ask: Asker) -> None:
        ask.access.return_value = replace(context(self.KB, self.TRACKER), record_group_ids=frozenset({self.PROJECT}))

    @classmethod
    def world(cls) -> Graph:
        g = Graph()
        for i in range(4):
            g.add(Node(f"file-{i}", f"file {i}", record_type="FILE", connector_id=cls.KB, connector_name="KB", state=None), readable=i > 0)
        for i in range(6):
            g.add(Node(f"ticket-{i}", f"ticket {i}", connector_id=cls.TRACKER), readable=i > 0)
        g.groups = {"ticket-0": cls.PROJECT, "ticket-1": cls.PROJECT, "ticket-2": cls.PROJECT}
        return g

    @staticmethod
    def total(text: str) -> str:
        return next(line for line in text.splitlines() if line.startswith("Total: "))

    @pytest.mark.parametrize(("containers", "n"), [
        ([[KB]], 3), ([[TRACKER]], 5), ([[KB, TRACKER]], 8), ([[PROJECT]], 2), ([[TRACKER], [PROJECT]], 2), ([[KB], [PROJECT]], 0), ([[KB], [TRACKER]], 0),
    ])
    async def test_it_counts_what_the_asker_can_open_there(self, ask: Asker, containers: list[list[str]], n: int) -> None:
        where = [field("container", *ids) for ids in containers]
        text = await ask(self.world(), *where)
        assert self.total(text) == f"Total: {n} matching records you can open (exact)"
        # Said back as it was asked.
        assert f"Conditions as applied: {json.dumps(where, separators=(',', ':'))}" in text.splitlines()

    async def test_the_condition_the_refusal_of_inside_names_gives_the_number(self, ask: Asker) -> None:
        text = await ask(self.world(), takes_ids("inside", self.KB))
        condition = json.loads(text[text.index("{"):text.index("}") + 1])
        assert self.total(await ask(self.world(), condition)) == "Total: 3 matching records you can open (exact)"

    async def test_a_source_the_caller_narrowed_to_holds_too(self, ask: Asker) -> None:
        _, text = await ask.once(self.world(), where=[field("container", self.KB, self.TRACKER)], sources=[self.TRACKER])
        assert self.total(text) == "Total: 5 matching records you can open (exact)"

    @pytest.mark.parametrize("name", ["container", "inside", "parent"])
    async def test_a_source_of_somebody_else_reads_as_an_id_that_names_nothing(self, ask: Asker, name: str) -> None:
        g = self.world()
        g.add(Node("theirs", "in a source the asker does not have", connector_id=uid("theirs")))
        said = [(await ask(g, takes_ids(name, i))).replace(i, "ID") for i in (uid("theirs"), uid("nowhere"))]
        assert said[0] == said[1] and self.total(said[0]) == "Total: 0 matching records you can open (exact)"

    async def test_a_source_beside_a_project_is_refused_rather_than_left_out(self, ask: Asker) -> None:
        for other in (self.PROJECT, uid("nowhere")):
            assert await ask(self.world(), field("container", self.KB, other)) == policy.SOURCES_AMONG_CONTAINERS


class TestASourceThatWasNotRead:
    """The access context names a source whose records are to be read one by one, which this tool does not do: no figure
    it could be part of is called exact."""

    KB, TRACKER = TestAWholeSourceAsContainer.KB, TestAWholeSourceAsContainer.TRACKER
    world, total = TestAWholeSourceAsContainer.world, staticmethod(TestAWholeSourceAsContainer.total)

    @pytest.fixture(autouse=True)
    def _two_sources(self, ask: Asker) -> None:
        listed = context(self.KB)
        ask.access.return_value = replace(
            listed, by_record_app_ids=frozenset({self.TRACKER}), app_names={**listed.app_names, self.TRACKER: "Tracker"})

    @pytest.mark.parametrize(("sources", "said"), [
        ([], f"3 matching records you can open ({policy.SOURCES_LEFT_OUT})"),
        ([KB, TRACKER], f"3 matching records you can open ({policy.SOURCES_LEFT_OUT})"),
        ([TRACKER], f"0 matching records you can open ({policy.SOURCES_LEFT_OUT})"),
        ([KB], "3 matching records you can open (exact)"),
    ])
    async def test_its_records_are_said_to_be_missing(self, ask: Asker, sources: list[str], said: str) -> None:
        _, text = await ask.once(self.world(), where=[], **({"sources": sources} if sources else {}))
        assert self.total(text) == f"Total: {said}"

    async def test_the_states_left_out_are_least_numbers_too(self, ask: Asker) -> None:
        listed = context("tracker")
        ask.access.return_value = replace(listed, by_record_app_ids=frozenset({self.TRACKER}))
        text = await ask(TestOpenIsMoreThanTheStateOpen.tracker(stored_open=1), field("state_category", "open"), limit=0)
        assert policy.SOURCES_LEFT_OUT in self.total(text)
        assert policy.OPEN_LEFT_OUT.format(counts="at least 3 not_started, at least 2 in_progress") in text.splitlines()

    async def test_one_that_is_not_to_be_named_reads_as_an_id_that_names_nothing(self, ask: Asker) -> None:
        ask.access.return_value = replace(ask.access.return_value, app_names=context(self.KB).app_names)
        said = [(await ask.once(self.world(), where=[], sources=[i]))[1].replace(i, "ID") for i in (self.TRACKER, uid("nowhere"))]
        assert said[0] == said[1]


class TestARoleStillBeingChecked:
    """The first "nobody assigned" question to a source starts the check that tells who may hold the role at all."""

    NOBODY = {"person": {"role": "assignee", "missing": True}}

    @staticmethod
    def tracker(*known: str) -> Graph:
        g = Graph()
        for connector in ("tracker", "other"):
            g.add(Node(f"{connector}-1", "Unassigned", connector_id=connector))
            g.add(Node(f"{connector}-2", "Assigned", connector_id=connector, people=[(ASSIGNED, "ann")]))
            if connector in known:
                g.carriers[connector] = frozenset({f"TICKET:{ASSIGNED}"})
        return g

    @pytest.fixture(autouse=True)
    def _both_sources(self, ask: Asker, monkeypatch: pytest.MonkeyPatch) -> None:
        ask.access.return_value = context("tracker", "other")
        monkeypatch.setattr(engine, "ROLE_CHECK_WAIT_SECONDS", 0.0)  # what is said when the wait was not enough

    @pytest.mark.parametrize(("known", "total", "label"), [
        ((), 0, policy.ROLES_STILL_CHECKED), (("tracker",), 1, policy.ROLES_STILL_CHECKED), (("tracker", "other"), 2, "exact"),
    ])
    async def test_the_total_is_exact_only_once_every_source_is_checked(
        self, ask: Asker, known: tuple[str, ...], total: int, label: str,
    ) -> None:
        text = await ask(self.tracker(*known), self.NOBODY)
        assert f"Total: {total} matching records you can open ({label})" in text.splitlines()
        assert ("(exact)" in text) is (label == "exact")

    async def test_the_number_not_checked_yet_is_of_the_records_the_asker_can_open(self, ask: Asker) -> None:
        g = self.tracker("tracker")
        for n in range(3, 8):
            g.add(Node(f"other-{n}", "Unassigned", connector_id="other"), readable=n < 5)
        g.add(Node("file-1", "Of a kind with no assignee", connector_id="tracker", record_type="FILE"))
        lines = (await ask(g, self.NOBODY)).splitlines()
        # Three wait for the check and one is of a source checked already, with no assignee for files: each said for itself.
        assert policy.ROLE_NOT_CHECKED.format(n=3, role="assignee") in lines
        assert policy.ROLE_NOT_WRITTEN.format(n=1, role="assignee") in lines

    async def test_a_source_with_no_record_that_waits_for_it_does_not_hold_the_answer_back(self, ask: Asker) -> None:
        g = self.tracker("tracker")
        g.readable.discard("other-1")
        assert (await ask(g, self.NOBODY)).startswith("Total: 1 matching records you can open (exact)")

    @pytest.mark.parametrize(("known", "n", "said"), [
        (("tracker",), 1, f"1 BUG; 1 could not be judged; {policy.ROLES_STILL_CHECKED}"), (("tracker", "other"), 2, "2 BUG"),
    ])
    async def test_the_tickets_left_out_say_that_a_source_is_still_checked_beside_an_exact_total(
        self, ask: Asker, known: tuple[str, ...], n: int, said: str,
    ) -> None:
        g = Graph()
        for connector, kind in (("tracker", "ISSUE"), ("tracker", "BUG"), ("other", "BUG")):
            g.add(Node(f"{connector}-{kind}", "Unassigned", connector_id=connector, item_type=kind))
        g.carriers.update(dict.fromkeys(known, frozenset({f"TICKET:{ASSIGNED}"})))
        lines = (await ask(g, self.NOBODY, field("item_type", "ISSUE"))).splitlines()
        assert lines[:2] == ["Total: 1 matching records you can open (exact)", policy.ISSUES_LEFT_OUT.format(n=n, counts=said)]

    async def test_a_record_ruled_out_by_another_condition_does_not_either(self, ask: Asker) -> None:
        text = await ask(self.tracker("tracker"), self.NOBODY, field("state_category", "done"))
        assert "Total: 0 matching records you can open (exact)" in text.splitlines()


    async def test_it_does_not_speak_for_commenters_whom_no_such_check_decides(self, ask: Asker) -> None:
        nobody_commented = {"person": {"role": "commenter", "missing": True}}
        g = self.tracker()
        text = await ask(g, nobody_commented)
        assert "carriers" not in g.calls, "nor is the check read, or waited for"
        assert policy.COMMENTERS_NOT_READ.format(n=4) in text.splitlines() and "Not checked yet" not in text
        assert f"Total: 0 matching records you can open ({policy.COMMENTERS_NOT_ALL_READ})" in text.splitlines()
        # Asked about both, each is said for itself.
        text = await ask(self.tracker(), {"any_of": [self.NOBODY, nobody_commented]})
        assert f"Total: 0 matching records you can open ({policy.ROLES_STILL_CHECKED}; {policy.COMMENTERS_NOT_ALL_READ})" in text.splitlines()
        assert policy.ROLE_NOT_CHECKED.format(n=2, role="assignee") in text.splitlines()
        assert policy.COMMENTERS_NOT_READ.format(n=4) in text.splitlines()
        # Checked for its assignees, a source is still not read for its commenters.
        text = await ask(self.tracker("tracker", "other"), {"any_of": [self.NOBODY, nobody_commented]})
        assert f"Total: 2 matching records you can open ({policy.COMMENTERS_NOT_ALL_READ})" in text.splitlines()


class TestAPersonNobodyIsFoundFor:
    """The directory may hold "Bob Ray" where a person asks for Bob Raymond."""

    SIMILAR = "Members with a similar name: Bob Ray (bob@acme.example). If one of them is meant, ask again with that email."

    @staticmethod
    def tracker() -> Graph:
        g = Graph()
        g.add(Node("T1", "Of Ann", people=[(ASSIGNED, "ann")]))
        g.add(Node("T2", "Of Bob, not for the asker", people=[(ASSIGNED, "bob")]), readable=False)
        g.add(Node("T3", "Of Max, not for the asker", people=[(ASSIGNED, "max")]), readable=False)
        return g

    async def said(self, ask: Asker, name: str) -> str:
        """What the answer adds to the line for a name no one has."""
        text = await ask(self.tracker(), {"person": {"role": "assignee", "name": name}})
        line = people_op._no_match({}, name, context("tracker"))
        assert text.startswith(line)
        return text.removeprefix(line).strip()

    async def test_members_who_share_a_word_of_the_name_are_named(self, ask: Asker) -> None:
        assert await self.said(ask, "Bob Raymond") == self.SIMILAR
        assert await self.said(ask, "Bob M. Longsurname") == self.SIMILAR

    @pytest.mark.parametrize("name", ["Zoe Nobody", "Max Nobody", "Bob Ray", "bob ray", "Max Raymond", "bo@acme.example", "Bo B."])
    async def test_nobody_else_is_hinted_at(self, ask: Asker, name: str) -> None:
        """Not someone only records name, and not a member of exactly that name: whoever is asked for by name and has no
        record the asker can open answers as a name no one has."""
        assert await self.said(ask, name) == ""

    async def test_where_emails_are_hidden_none_is_shown(self, ask: Asker, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HIDE_EMAIL", "true")
        assert await self.said(ask, "Bob Raymond") == (
            "Members with a similar name: Bob Ray. If one of them is meant, ask again with that name.")

    @pytest.mark.parametrize("run", ["service_agent", "is_service_account"])
    async def test_a_run_the_member_list_is_kept_from_names_none(self, monkeypatch: pytest.MonkeyPatch, run: str) -> None:
        assert await self.said(Asker(monkeypatch, **{run: True}), "Bob Raymond") == ""

    async def test_a_member_list_that_cannot_be_read_costs_only_the_names(self, ask: Asker, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(Graph, "get_organization_users", AsyncMock(side_effect=RuntimeError("graph down")))
        assert await self.said(ask, "Bob Raymond") == ""


class TestTheSourcesOwnWords:
    async def test_a_word_of_the_source_asked_of_a_field_with_fixed_values_names_the_field_that_holds_it(self, ask: Asker) -> None:
        for name, holds in (("status", "source_status"), ("state_category", "source_status for a ticket, project_status for a project, release or iteration")):
            text = await ask(Graph(), field(name, "Selected for Development"))
            assert "has no value ['Selected for Development']; values: " in text
            assert f" (for the source's own words use {holds})" in text
        assert "source's own words" not in await ask(Graph(), field("priority", "P0"))

    def test_the_named_fields_hold_every_type_of_record_the_field_is_about(self) -> None:
        """A project's "Planned" stands in project_status: told of source_status alone, "which projects are planned" found none."""
        told = {name: spec for name, spec in FIELDS.items() if spec.own_words_in}
        assert set(told) == {"status", "state_category"}
        for spec in told.values():
            named = [FIELDS[word] for word in re.findall(r"[a-z]+_status", spec.own_words_in or "")]
            # A pull request's own words are in no field.
            assert (spec.record_types or set()) - {t for f in named for t in f.record_types or ()} <= {"PULL_REQUEST"}, spec.name

    async def test_a_project_is_found_by_the_field_named_for_it(self, ask: Asker) -> None:
        g = Graph(project={"p": {"status": "Planned"}})
        g.add(Node("p", "Apollo", record_type="PROJECT", state="not_started"))
        for name, n in (("project_status", 1), ("source_status", 0)):
            text = await ask(g, field("record_type", "PROJECT"), field(name, "Planned"))
            assert f"Total: {n} matching records you can open" in text, name

    async def test_urgent_is_the_priority_the_connectors_store_for_it(self, ask: Asker) -> None:
        stored = ValueMapper().map_priority("Urgent")
        for word in ("Urgent", "URGENT", "urgent"):
            assert f'"in":["{stored.value}"]' in await ask(Graph(), field("priority", word))
        assert VALUE_ALIASES["priority"]["URGENT"] == stored.value


def rows(text: str) -> list[dict[str, Any]]:
    return [json.loads(line.removeprefix("- ")) for line in text.splitlines() if line.startswith("- {")]


class TestTheDateAQuestionReadsByStandsInTheRow:
    """A list of what is past due that states no due date was read again record by record."""

    @staticmethod
    def tracker() -> Graph:
        g = Graph()
        for i, day in (("T1", "2026-03-04"), ("T2", "2026-03-02")):
            g.add(Node(i, i))
            g.ticket[i] = {"dueAt": day_start_ms(day), "resolvedAt": day_start_ms("2026-03-09"), "createdAt": 0}
        g.add(Node("T3", "No date"))
        g.add(Node("T4", "Not for the asker"), readable=False)
        g.ticket["T4"] = {"dueAt": day_start_ms("2026-03-03")}
        return g

    @pytest.mark.parametrize("args", [
        {"where": [{"field": "due", "to": "2026-03-31"}], "sort": "due asc"},
        {"where": [{"any_of": [{"field": "due", "from": "2026-01-01"}, field("priority", "HIGH")]}], "sort": "due asc"},
        {"where": [{"field": "due", "missing": False}], "sort": "due asc"},
    ])
    async def test_a_row_states_the_date_it_is_filtered_and_sorted_by(self, ask: Asker, args: dict[str, Any]) -> None:
        where = args.pop("where")
        assert [(r["title"], r["due"]) for r in rows(await ask(self.tracker(), *where, **args))] == [
            ("T2", "2026-03-02"), ("T1", "2026-03-04")]

    async def test_a_sort_alone_shows_it_and_a_record_without_one_shows_none(self, ask: Asker) -> None:
        listed = rows(await ask(self.tracker(), field("record_type", "TICKET"), sort="due desc"))
        assert [r.get("due") for r in listed] == ["2026-03-04", "2026-03-02", None]

    async def test_a_number_the_rows_are_sorted_by_is_shown_too(self, ask: Asker) -> None:
        listed = rows(await ask(self.tracker(), field("record_type", "TICKET"), sort="resolution_days desc"))
        assert isinstance(listed[0]["resolution_days"], int)

    async def test_a_question_that_does_not_read_by_it_gets_no_longer_rows(self, ask: Asker) -> None:
        listed = rows(await ask(self.tracker(), field("record_type", "TICKET")))
        assert listed and not any({"due", "resolution_days"} & r.keys() for r in listed)

    def test_an_answer_can_cite_the_row_for_it(self) -> None:
        assert op.row_facts({"title": "T1", "type": "TICKET", "due": "2026-03-04"}) == "type TICKET · due 2026-03-04"


class TestACountNamesTheRecordTypesBehindIt:
    """A question that names a source alone counts the files attached to its tickets as well: 281 "tickets" for 280."""

    @staticmethod
    def tracker() -> Graph:
        g = Graph()
        for i in range(5):
            g.add(Node(f"T{i}", f"T{i}"))
            g.ticket[f"T{i}"] = {"priority": "HIGH", "dueAt": day_start_ms("2026-03-04")} if i < 3 else {}
        g.add(Node("F1", "log.txt", record_type="FILE", state=None))
        g.add(Node("P1", "Not for the asker", record_type="PROJECT"), readable=False)
        return g

    async def test_the_total_does(self, ask: Asker) -> None:
        text = await ask(self.tracker(), field("source", "TRACKER"), limit=0)
        assert text.splitlines()[:2] == ["Total: 6 matching records you can open (exact)", "By type: 5 TICKET, 1 FILE."]

    async def test_a_question_that_keeps_to_one_type_is_not_told_it_again(self, ask: Asker) -> None:
        assert "By type" not in await ask(self.tracker(), field("record_type", "TICKET"))
        assert "By type" in await ask(self.tracker(), field("record_type", "TICKET", "FILE"))

    async def test_the_records_without_a_value_do(self, ask: Asker) -> None:
        # Priority, not due: a ticket of a connector not known to store due dates has one that is not known.
        text = await ask(self.tracker(), field("priority", "HIGH"))
        assert "Not matched, because the record holds no value for the field: 3 lack priority: 2 TICKET, 1 FILE" in text.splitlines()
        text = await ask(self.tracker(), {"not": field("priority", "HIGH")})
        assert "a record with no value: 3 with no priority: 2 TICKET, 1 FILE." in text

    async def test_the_group_of_records_without_the_value_does(self, ask: Asker) -> None:
        lines = (await ask(self.tracker(), field("source", "TRACKER"), group_by={"field": "priority"}, limit=0)).splitlines()
        assert "- HIGH: 3 (exact)" in lines and "- (no priority): 3 (exact): 2 TICKET, 1 FILE" in lines

    async def test_many_types_are_summed_up(self, ask: Asker) -> None:
        g = Graph()
        for n, kind in enumerate(("FILE", "MAIL", "MESSAGE", "PROJECT", "WEBPAGE", "CASE"), start=1):
            for i in range(n):
                g.add(Node(f"{kind}-{i}", kind, record_type=kind))
        text = await ask(g, field("source", "TRACKER"), limit=0)
        assert "By type: 6 CASE, 5 WEBPAGE, 4 PROJECT, 3 MESSAGE, 3 others." in text.splitlines()

    async def test_a_count_that_stopped_names_none(self, ask: Asker, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(op, "run_record_query", partial(op.run_record_query, scan_cap=2))
        _, text = await ask.once(self.tracker(), where=[field("source", "TRACKER")])
        assert text.startswith("Total: at least 2") and "By type" not in text

    async def test_records_whose_commenters_were_not_read_are_told_from_those_without_one_by_their_own_types(self, ask: Asker) -> None:
        g = Graph()
        for n in range(3):
            g.add(Node(f"T{n}", "Ticket", connector_name="JIRA"))
        g.add(Node("F1", "notes.pdf", connector_name="JIRA", record_type="FILE"))
        lines = (await ask(g, group_by={"person_role": "commenter"}, limit=0)).splitlines()
        # Jira's files carry no comments, so nobody commented there; its tickets do, and nobody read who.
        assert "- (no commenter): 1 (exact): 1 FILE" in lines
        assert "- unknown (commenters not read): 3 (exact): 3 TICKET" in lines

