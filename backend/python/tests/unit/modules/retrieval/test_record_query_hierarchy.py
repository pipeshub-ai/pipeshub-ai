"""The hierarchy of work records in find_records: ``inside`` on an epic, story or
project, the ``parent`` field, the zero guards, and how a zero is labelled when
the source has not declared how it stores sub-items (``docs/record-query.md``,
Hierarchy).

The tracker world: an epic with five direct children (two open, three done),
sub-tasks below two of them, a story the asker cannot open with a sub-task of
its own, a file attached to the epic, and a design page the epic links to.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app import edition_config
from app.agents.actions.knowledge_graph.ops import record_query as tool
from app.agents.actions.knowledge_graph.ops.record_query import NO_MATCHES_MSG, render
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.modules.retrieval.entity_permissions import EntityAccessError
from app.modules.retrieval.record_query import engine, extensions, policy
from app.modules.retrieval.record_query.engine import QueryNotRunnable, run_record_query
from app.modules.retrieval.record_query.inside import InsideValue
from app.modules.retrieval.record_query.membership import (
    ConnectorDeclaration,
    DeclaredMembership,
    LinkDirection,
    Membership,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_types import MembershipKind
from app.utils import clock
from tests.support.log_capture import (
    assert_not_logged,
    assert_text_free,
    failure_line,
)
from tests.unit.modules.retrieval.record_query_conformance.graph import (
    Node,
    WorkGraph,
    context,
)

OPEN = {"field": "state_category", "in": ["open", "in_progress", "not_started"]}


@pytest.fixture(autouse=True)
def _inside_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", (
        "app.modules.retrieval.record_query.inside:INSIDE", "app.modules.retrieval.record_query.attached:ATTACHED_TO"))
    extensions.registry.cache_clear()
    yield
    extensions.registry.cache_clear()


def tracker() -> WorkGraph:
    g = WorkGraph()
    g.add(Node("E", "Checkout epic", item_type="EPIC"))
    g.add(Node("S1", "Story one", item_type="STORY", state="open"), "E")
    g.add(Node("S2", "Story two", item_type="STORY", state="in_progress"), "E")
    g.add(Node("S3", "Story three", item_type="STORY", state="done"), "E")
    g.add(Node("S4", "Story four", item_type="STORY", state="done"), "E")
    g.add(Node("S5", "Story five", item_type="STORY", state="done"), "E")
    g.add(Node("T1", "Sub-task one", item_type="SUBTASK", state="open"), "S1")
    g.add(Node("T2", "Sub-task two", item_type="SUBTASK", state="done"), "S1")
    g.add(Node("T3", "Sub-task three", item_type="SUBTASK", state="open"), "S3")
    g.add(Node("H", "Hidden story", item_type="STORY", state="open"), "E", readable=False)
    g.add(Node("HT", "Below the hidden story", item_type="SUBTASK", state="open"), "H")
    g.add(Node("F", "attachment.pdf", record_type="FILE", state=None))
    g.attachments.append(("E", "F"))
    g.add(Node("P", "Design page", record_type="CONFLUENCE_PAGE", state=None, connector_id="tracker"))
    g.links.append(("E", "P", "LINKED_TO"))
    return g


async def ask(g: WorkGraph, where: list[dict[str, Any]], **query: Any) -> Any:  # noqa: ANN401
    options = query.pop("_engine", {})
    q = RecordQuery.model_validate({"where": where, "limit": 50, **query})
    result = await run_record_query(g, context("tracker"), q, **options)
    return q, result


def ids(result: Any) -> set[str]:  # noqa: ANN401
    return {r["record_id"] for r in result.rows}


# ---------------------------------------------------------------- the reported case: open children of an epic


async def test_open_children_of_an_epic_are_counted_not_answered_zero() -> None:
    q, result = await ask(tracker(), [{"inside": {"id": "E", "depth": 1}}, OPEN])
    assert (result.total, ids(result), result.approximate, result.not_exact) == (2, {"S1", "S2"}, False, [])
    text = render(q, result)
    assert "Total: 2 matching records you can open (exact)" in text
    assert ("Within Checkout epic: 5 sub-items found, 1 level down; sub-items more than 1 level down are not "
            "counted.") in text


async def test_open_items_anywhere_under_an_epic_stop_at_a_record_the_asker_cannot_open() -> None:
    q, result = await ask(tracker(), [{"inside": {"id": "E"}}, OPEN])
    # H and everything below it are hidden; the attachment is not work.
    assert ids(result) == {"S1", "S2", "T1", "T3"}
    assert policy.DEPTH_SENTENCE in render(q, result)


async def test_parent_in_is_the_same_walk_as_inside_at_depth_one() -> None:
    _, by_parent = await ask(tracker(), [{"field": "parent", "in": ["E"]}, OPEN])
    _, by_inside = await ask(tracker(), [{"inside": {"id": "E", "depth": 1}}, OPEN])
    assert by_parent.model_dump() == by_inside.model_dump()


async def test_parent_in_several_records_counts_the_children_of_each() -> None:
    _, result = await ask(tracker(), [{"field": "parent", "in": ["S1", "S3"]}])
    assert ids(result) == {"T1", "T2", "T3"}


async def test_a_story_named_beside_its_epic_is_counted_as_the_epics_child() -> None:
    both = [{"field": "parent", "in": ["E", "S1"]}]
    q, result = await ask(tracker(), both)
    assert ids(result) == {"S1", "S2", "S3", "S4", "S5", "T1", "T2"}
    assert (result.total, result.approximate) == (7, False)
    assert "Within Checkout epic, Story one: 7 sub-items found, 1 level down" in render(q, result)
    # The order the parents are named in changes nothing.
    _, swapped = await ask(tracker(), [{"field": "parent", "in": ["S1", "E"]}])
    assert swapped.matched_ids == result.matched_ids


async def test_a_record_that_lies_below_itself_is_not_its_own_sub_item() -> None:
    g = tracker()
    g.children.append(("T1", "S1"))
    _, alone = await ask(g, [{"field": "parent", "in": ["S1"]}])
    assert ids(alone) == {"T1", "T2"}
    _, deep = await ask(g, [{"inside": {"id": "S1"}}])
    assert ids(deep) == {"T1", "T2"}
    _, both = await ask(g, [{"field": "parent", "in": ["S1", "T1"]}])
    assert ids(both) == {"S1", "T1", "T2"}


async def test_a_named_parent_the_asker_cannot_open_is_not_counted_and_opens_nothing() -> None:
    g = tracker()
    _, both = await ask(g, [{"field": "parent", "in": ["E", "H"]}])
    _, epic = await ask(g, [{"field": "parent", "in": ["E"]}])
    assert (both.total, both.matched_ids, both.notes) == (epic.total, epic.matched_ids, epic.notes)
    # HT lies below the epic only through the hidden story.
    _, below = await ask(g, [{"field": "parent", "in": ["E", "HT"]}])
    assert ids(below) == {"S1", "S2", "S3", "S4", "S5"}


async def test_the_named_parents_are_read_once() -> None:
    g = tracker()
    # H is closed to the asker, "none" names nothing: neither is asked for again.
    _, result = await ask(g, [{"field": "parent", "in": ["H", "E", "none"]}])
    assert result.total == 5
    assert g.facts_read.count("E") == 1
    # The roots, then the records the walk reached.
    assert [c for c in g.calls if c in ("check", "rows")] == ["check", "rows", "check", "rows"]


async def test_a_walk_from_nested_parents_stopped_at_its_cap_is_approximate() -> None:
    q, result = await ask(tracker(), [{"field": "parent", "in": ["E", "S1"]}], _engine={"walk_node_cap": 3})
    assert result.approximate and result.total < 7
    assert "approximate: the walk stopped at its limit" in render(q, result)


# ---------------------------------------------------------------- a root of an app the request leaves out


def _two_apps() -> WorkGraph:
    g = tracker()
    g.add(Node("O", "Other epic", item_type="EPIC", connector_id="other"))
    g.add(Node("O1", "Other story", item_type="STORY", connector_id="other"), "O")
    return g


@pytest.mark.parametrize("below", [
    lambda root: {"inside": {"id": root, "depth": 1}}, lambda root: {"field": "parent", "in": [root]},
], ids=["inside", "parent"])
@pytest.mark.parametrize(("in_reach", "apps"), [(("tracker",), None), (("tracker", "other"), ["tracker"])],
                         ids=["app out of reach", "app filtered out"])
async def test_a_root_of_an_app_left_out_reads_as_an_id_that_names_nothing(
    below: Any, in_reach: tuple[str, ...], apps: list[str] | None,  # noqa: ANN401
) -> None:
    async def answer(root: str) -> tuple[dict[str, Any], str]:
        query = RecordQuery.model_validate({"where": [below(root)], "limit": 50})
        result = await run_record_query(_two_apps(), context(*in_reach), query, apps=apps)
        return result.model_dump(exclude={"resolved_query"}), render(query, result).replace(root, "ID")

    assert await answer("O") == await answer("no-such-record")


async def test_a_left_out_parent_is_not_named_beside_one_that_is_read() -> None:
    query = RecordQuery.model_validate({"where": [{"field": "parent", "in": ["E", "O"]}], "limit": 50})
    result = await run_record_query(_two_apps(), context("tracker", "other"), query, apps=["tracker"])
    assert result.total == 5 and "Other epic" not in render(query, result)
    # With both apps read, both parents are.
    both = await run_record_query(_two_apps(), context("tracker", "other"), query)
    assert both.total == 6 and "Checkout epic, Other epic" in render(query, both)


@pytest.mark.parametrize("in_reach", [("tracker", "other"), ("tracker",)], ids=["app filtered out", "app out of reach"])
async def test_a_left_out_record_on_the_way_is_passed_through_but_not_counted_or_named(in_reach: tuple[str, ...]) -> None:
    g = WorkGraph()
    g.add(Node("R", "Root epic"))
    g.add(Node("M", "Middle story", connector_id="other"), "R")
    g.add(Node("C", "Child task"), "M")
    query = RecordQuery.model_validate({"where": [{"inside": {"id": "R"}}], "limit": 50})
    result = await run_record_query(g, context(*in_reach), query, apps=["tracker"])
    assert (result.matched_ids, result.total, result.approximate) == ({"C"}, 1, False)
    text = render(query, result)
    assert "Within Root epic: 1 sub-item found" in text and "Middle story" not in text
    # A record the asker cannot open is another matter: it ends the way.
    g.readable.discard("M")
    assert (await run_record_query(g, context(*in_reach), query, apps=["tracker"])).total == 0


async def test_an_extension_that_names_a_left_out_root_without_reading_it_walks_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Unread:
        name, model, description = "unread", InsideValue, ""

        async def resolve(self, value: InsideValue, ctx: Any) -> extensions.Resolution:  # noqa: ANN401
            return extensions.Resolution(walk=extensions.Walk((value.id,), frozenset({"TICKET"})))

        def record_ids(self, value: InsideValue) -> list[str]:
            return [value.id]

        def with_record_ids(self, value: InsideValue, ids: list[str]) -> InsideValue:
            return value

        def summary(self, value: Any, resolution: Any, walk: Any) -> str:  # noqa: ANN401
            return "walked"

    monkeypatch.setattr(edition_config, "record_query_extensions", ("x:UNREAD",))
    monkeypatch.setattr(extensions, "_load", lambda path: extensions.RecordQueryExtension(conditions=(Unread(),)))
    extensions.registry.cache_clear()
    query = RecordQuery.model_validate({"where": [{"unread": {"id": "O"}}]})
    left_out = await run_record_query(_two_apps(), context("tracker", "other"), query, apps=["tracker"])
    assert (left_out.total, left_out.notes) == (0, [])
    assert (await run_record_query(_two_apps(), context("tracker", "other"), query)).notes == ["walked"]


def _collection(folder_app: str | None) -> WorkGraph:
    """A folder of a collection with a file and a sub-folder that holds one more file."""
    g = tracker()
    for record, app, parent in (("FOLD", folder_app, None), ("DOC", "kb", "FOLD"), ("SUB", "kb", "FOLD"),
                                ("DEEP", "kb", "SUB")):
        g.add(Node(record, f"Name of {record}", record_type="FILE", state=None, connector_id=app), parent)
    return g


@pytest.mark.parametrize(("folder_app", "apps", "want"), [
    pytest.param("kb", None, 3, id="no filter"),
    pytest.param("kb", ["kb"], 3, id="filtered to the collection"),
    pytest.param("kb", ["tracker"], 0, id="filtered to another app"),
    pytest.param("demo", None, 0, id="demo data off"),
    pytest.param(None, None, 0, id="no app stored"),
])
async def test_a_folder_of_a_collection_counts_only_when_its_app_is_read(
    folder_app: str | None, apps: list[str] | None, want: int, caplog: pytest.LogCaptureFixture,
) -> None:
    query = RecordQuery.model_validate({"where": [{"inside": {"id": "FOLD"}}], "limit": 50})
    with caplog.at_level(logging.DEBUG, logger=engine.logger.name):
        result = await run_record_query(_collection(folder_app), context("tracker", "kb"), query, apps=apps)
    assert (result.total, result.approximate, result.not_exact) == (want, False, [])
    assert bool(result.notes) is bool(want)
    # A record the asker can open but whose app is not read is dropped without a word in the answer: the log says which.
    dropped = [r for r in caplog.records if r.getMessage() == "record_query.record_app_not_read"]
    assert [(r.levelno, r.record_id, getattr(r, "connector_id", None)) for r in dropped] == (
        [] if want else [(logging.DEBUG, "FOLD", folder_app)])
    assert_text_free(caplog.records, "Name of")


async def test_a_record_the_asker_cannot_open_is_not_logged_as_left_out_for_its_app(
    caplog: pytest.LogCaptureFixture,
) -> None:
    g = _collection("demo")
    g.readable.discard("FOLD")
    with caplog.at_level(logging.DEBUG, logger=engine.logger.name):
        await ask(g, [{"inside": {"id": "FOLD"}}])
    assert_not_logged(caplog.records, "record_app_not_read")


async def test_the_answer_through_find_records_states_the_count(monkeypatch: pytest.MonkeyPatch) -> None:
    g, epic = tracker(), "3b0c7a52-5d0e-4f43-9f0b-6f1f3a1c2d4e"  # the tool takes an id of the form a stored one has
    g.children += [(epic, child) for parent, child in g.children if parent == "E"]
    g.add(replace(g.nodes["E"], id=epic))
    monkeypatch.setattr(tool, "load_entity_access_context", AsyncMock(return_value=context("tracker")))
    monkeypatch.setattr(tool, "cite_listed_records", AsyncMock(return_value={}))
    monkeypatch.setattr(tool, "start_search", lambda *a, **k: None)
    monkeypatch.setattr(tool, "finish_recall", AsyncMock(return_value=None))
    state = {"graph_provider": g, KNOWLEDGE_GRAPH_POLICY_STATE_KEY: KnowledgeGraphPolicy(
        mode=KnowledgeGraphMode.FULL, record_query=True)}
    ok, text = await tool.execute_find_records(state, where=[{"inside": {"id": epic, "depth": 1}}, OPEN])
    assert ok and "Total: 2 matching records you can open (exact)" in text and NO_MATCHES_MSG not in text


# ---------------------------------------------------------------- a zero the source has not confirmed


async def test_an_undeclared_source_with_no_sub_items_gives_a_labelled_zero_never_an_exact_one() -> None:
    q, result = await ask(tracker(), [{"inside": {"id": "T1"}}])
    assert result.total == 0 and result.not_exact == [policy.UNDECLARED_ZERO]
    text = render(q, result)
    assert "(exact)" not in text.splitlines()[0] and NO_MATCHES_MSG not in text


async def test_a_declared_parent_child_zero_is_exact() -> None:
    async def declared(ctx: Any, connector_ids: Any) -> dict[str, ConnectorDeclaration]:  # noqa: ANN401
        return {"tracker": ConnectorDeclaration("tracker", {"TICKET": DeclaredMembership(
            Membership(MembershipKind.PARENT_CHILD))})}

    _, result = await ask(tracker(), [{"inside": {"id": "T1"}}], _engine={"declarations": declared})
    assert (result.total, result.not_exact) == (0, [])


async def test_children_the_asker_cannot_open_read_as_none() -> None:
    g = tracker()
    g.readable -= {"S1", "S2", "S3", "S4", "S5", "F"}
    _, result = await ask(g, [{"inside": {"id": "E", "depth": 1}}])
    _, twin = await ask(_without(g, {"S1", "S2", "S3", "S4", "S5", "F", "H", "HT", "T1", "T2", "T3"}),
                        [{"inside": {"id": "E", "depth": 1}}])
    assert result.model_dump() == twin.model_dump()
    assert result.not_exact == [policy.UNDECLARED_ZERO]


def _without(g: WorkGraph, hidden: set[str]) -> WorkGraph:
    out = WorkGraph()
    for n in g.nodes.values():
        if n.id not in hidden:
            out.nodes[n.id] = n
    out.children = [(p, c) for p, c in g.children if p not in hidden and c not in hidden]
    out.links = [link for link in g.links if not {link[0], link[1]} & hidden]
    out.readable = g.readable - hidden
    return out


@pytest.mark.parametrize("root_type", ["ITERATION", "RELEASE", "PROJECT", "PULL_REQUEST"])
async def test_a_root_type_with_no_declared_membership_is_refused(root_type: str) -> None:
    g = tracker()
    g.add(Node("R", "Sprint 9", record_type=root_type))
    with pytest.raises(QueryNotRunnable, match=f"{root_type} records"):
        await ask(g, [{"inside": {"id": "R"}}])


# ---------------------------------------------------------------- declared mechanisms


async def test_a_declared_link_walks_one_hop_in_its_direction_and_not_the_roots_children() -> None:
    g = tracker()
    g.add(Node("PR", "Payments project", record_type="PROJECT", connector_id="tracker"))
    g.add(Node("I1", "Issue one"))
    g.add(Node("I2", "Issue two"))
    g.add(Node("I1a", "Sub-issue", state="open"), "I1")
    g.add(Node("C", "Child by edge only"), "PR")
    g.links += [("PR", "I1", "IN_PROJECT"), ("PR", "I2", "IN_PROJECT"), ("I2", "PR", "IN_PROJECT_BACK")]

    async def declared(ctx: Any, connector_ids: Any) -> dict[str, ConnectorDeclaration]:  # noqa: ANN401
        return {"tracker": ConnectorDeclaration("tracker", {"PROJECT": DeclaredMembership(
            Membership(MembershipKind.LINK, relation="IN_PROJECT", direction=LinkDirection.OUT))})}

    _, direct = await ask(g, [{"inside": {"id": "PR", "depth": 1}}], _engine={"declarations": declared})
    _, deep = await ask(g, [{"inside": {"id": "PR", "depth": 2}}], _engine={"declarations": declared})
    assert ids(direct) == {"I1", "I2"} and ids(deep) == {"I1", "I2", "I1a"}


async def test_a_declared_property_reads_each_members_own_field() -> None:
    g = tracker()
    g.add(Node("SP", "Sprint 9", record_type="ITERATION", external_id="sprint-9"))
    g.nodes["T1"].iteration_ids = ["sprint-9"]
    g.nodes["S2"].iteration_ids = ["sprint-9", "sprint-8"]

    async def declared(ctx: Any, connector_ids: Any) -> dict[str, ConnectorDeclaration]:  # noqa: ANN401
        return {"tracker": ConnectorDeclaration("tracker", {"ITERATION": DeclaredMembership(
            Membership.parse("property:iteration_id"))})}

    _, result = await ask(g, [{"inside": {"id": "SP"}}], _engine={"declarations": declared})
    assert ids(result) == {"T1", "S2"} and result.not_exact == []


async def test_a_mechanism_newer_than_the_last_full_sync_is_not_exact() -> None:
    async def declared(ctx: Any, connector_ids: Any) -> dict[str, ConnectorDeclaration]:  # noqa: ANN401
        return {"tracker": ConnectorDeclaration("tracker", {"TICKET": DeclaredMembership(
            Membership(MembershipKind.PARENT_CHILD), version=2)}, completed_version=1)}

    _, result = await ask(tracker(), [{"inside": {"id": "E", "depth": 1}}], _engine={"declarations": declared})
    assert result.total == 5 and result.not_exact == [policy.STALE_MEMBERSHIP]


async def test_a_failed_declaration_read_fails_the_query() -> None:
    async def broken(ctx: Any, connector_ids: Any) -> dict[str, ConnectorDeclaration]:  # noqa: ANN401
        raise RuntimeError("store down")

    with pytest.raises(Exception, match="Record query failed"):
        await ask(tracker(), [{"inside": {"id": "E"}}], _engine={"declarations": broken})


async def test_declarations_are_read_only_for_the_askers_connectors() -> None:
    asked: list[list[str]] = []

    async def reader(ctx: Any, connector_ids: Any) -> dict[str, ConnectorDeclaration]:  # noqa: ANN401
        asked.append(list(connector_ids))
        return {}

    g = tracker()
    g.add(Node("X", "Elsewhere", connector_id="other"))
    await ask(g, [{"field": "parent", "in": ["E", "X"]}], _engine={"declarations": reader})
    assert asked == [["tracker"]]


@pytest.mark.parametrize("text", ["sibling", "link:", "property:", "property:person", "property:no_such_field"])
def test_an_unknown_mechanism_is_refused(text: str) -> None:
    with pytest.raises(ValueError):
        Membership.parse(text)


# ---------------------------------------------------------------- the parent field


async def test_parent_missing_counts_records_with_no_parent_the_asker_can_open() -> None:
    _, result = await ask(tracker(), [{"field": "parent", "missing": True}, {"field": "record_type", "in": ["TICKET"]}])
    # HT's parent is hidden: it reads as having none.
    assert ids(result) == {"E"} | ({"HT"} if "HT" in tracker().readable else set())
    g = tracker()
    g.readable.add("HT")
    _, result = await ask(g, [{"field": "parent", "missing": True}, {"field": "record_type", "in": ["TICKET"]}])
    assert ids(result) == {"E", "HT"}


async def test_group_by_parent_names_readable_parents_and_adds_up_to_the_total() -> None:
    g = tracker()
    g.readable.add("HT")
    q, result = await ask(g, [{"field": "record_type", "in": ["TICKET"]}], group_by={"field": "parent"}, top=2)
    parts = sum(x.count for x in [*result.groups, *result.unassigned, *([result.other] if result.other else [])])
    assert parts == result.total
    assert [x.label for x in result.groups] == ["Checkout epic", "Story one"]
    assert [(x.label, x.count) for x in result.unassigned] == [(policy.NO_READABLE_PARENT, 2)]
    assert result.other is not None and result.other.label == policy.OTHER_GROUP
    assert "Hidden story" not in render(q, result)


async def test_group_by_parent_past_the_key_cap_is_labelled() -> None:
    q, result = await ask(tracker(), [{"field": "record_type", "in": ["TICKET"]}], group_by={"field": "parent"},
                          _engine={"group_key_cap": 1})
    assert result.groups_capped and policy.TOP_GROUPS_CAPPED in render(q, result)
    parts = sum(x.count for x in [*result.groups, *result.unassigned, *([result.other] if result.other else [])])
    assert parts == result.total


@pytest.mark.parametrize("where", [
    [{"not": {"field": "parent", "in": ["E"]}}],
    [{"any_of": [{"field": "parent", "in": ["E"]}, {"field": "priority", "in": ["HIGH"]}]}],
])
def test_parent_in_goes_only_at_the_top_level(where: list[dict[str, Any]]) -> None:
    with pytest.raises(ValueError):
        RecordQuery.model_validate({"where": where})


async def test_parent_in_and_inside_together_are_refused() -> None:
    with pytest.raises(QueryNotRunnable):
        await ask(tracker(), [{"field": "parent", "in": ["E"]}, {"inside": {"id": "S1"}}])


@pytest.mark.parametrize("word", ["epic", "parent", "sub-task", "subtask", "child", "sub-issue", "Sub-Tasks"])
def test_describe_answers_hierarchy_words_with_how_to_ask(word: str) -> None:
    q = RecordQuery.model_validate({"where": [{"field": "record_type", "in": ["TICKET"]}], "describe": [word]})
    assert q.asks_for_hierarchy and q.attribute_lookups == []
    assert policy.HIERARCHY_GUIDE in render(q, _empty())


def _empty() -> Any:  # noqa: ANN401
    from app.modules.retrieval.record_query.model import RecordQueryResult

    return RecordQueryResult(total=0, checked_all=True)


# ---------------------------------------------------------------- zero guards


async def test_linked_to_a_record_with_no_links_but_with_sub_items_points_to_inside() -> None:
    _, result = await ask(tracker(), [{"linked_to": {"ids": ["S1"]}}])
    assert result.total == 0
    assert policy.LINKED_ZERO_GUARD.format(record_id="S1", n="2") in result.notes


@pytest.mark.parametrize("missing", [{"left_out": True}, {"by_record_app_ids": frozenset({"not-read"})}])
@pytest.mark.parametrize(("where", "pointer"), [
    ({"linked_to": {"ids": ["S1"]}}, policy.LINKED_ZERO_GUARD.format(record_id="S1", n="2")),
    ({"inside": {"id": "T1"}}, policy.INSIDE_ZERO_GUARD.format(record_id="T1", n="1")),
])
async def test_no_pointer_says_none_when_a_source_was_left_out(missing: dict[str, Any], where: dict[str, Any], pointer: str) -> None:
    """A pointer reads "has no links you can open": what was not read may hold one."""
    g = tracker()
    g.links.append(("T1", "P", "LINKED_TO"))
    query = RecordQuery.model_validate({"where": [where], "limit": 50})
    whole = await run_record_query(g, context("tracker"), query)
    result = await run_record_query(g, replace(context("tracker"), **missing), query)
    assert (whole.total, pointer in whole.notes, policy.SOURCES_LEFT_OUT in whole.not_exact) == (0, True, False)
    assert (result.total, result.notes, policy.SOURCES_LEFT_OUT in result.not_exact, result.checked_all) == (
        0, [n for n in whole.notes if n != pointer], True, False)


async def test_a_link_to_a_record_they_cannot_open_is_no_plain_zero_when_something_was_left_out() -> None:
    """Whether the record is one that no list reaches is not known. A source that is only not read changes nothing: the check
    decided the link there too."""
    g = tracker()
    g.add(Node("closed", "not theirs"), readable=False)
    for name in ("closed", "nowhere"):
        query = RecordQuery.model_validate({"where": [{"linked_to": {"ids": [name]}}], "limit": 50})
        said = [await run_record_query(g, replace(context("tracker"), **missing), query)
                for missing in ({}, {"left_out": True}, {"by_record_app_ids": frozenset({"not-read"})})]
        assert [(r.total, r.not_exact, r.checked_all) for r in said] == [
            (0, [], True), (0, [policy.SOURCES_LEFT_OUT], False), (0, [], True)]


async def test_a_left_out_record_with_sub_items_in_an_app_that_is_read_points_to_nothing() -> None:
    g = _two_apps()
    g.add(Node("X", "Child of another app", item_type="STORY"), "O")
    query = RecordQuery.model_validate({"where": [{"linked_to": {"ids": ["O"]}}], "limit": 50})
    result = await run_record_query(g, context("tracker", "other"), query, apps=["tracker"])
    assert (result.total, result.notes) == (0, [])
    # With its app read, the pointer is there.
    both = await run_record_query(g, context("tracker", "other"), query)
    assert policy.LINKED_ZERO_GUARD.format(record_id="O", n="2") in both.notes


async def test_inside_a_record_with_no_sub_items_but_with_links_points_to_linked_to() -> None:
    g = tracker()
    g.links.append(("T1", "P", "LINKED_TO"))
    _, result = await ask(g, [{"inside": {"id": "T1"}}])
    assert policy.INSIDE_ZERO_GUARD.format(record_id="T1", n="1") in result.notes


async def test_the_pointer_to_links_leaves_out_records_of_an_app_that_is_not_read() -> None:
    g = _two_apps()
    g.links += [("T1", "O", "LINKED_TO"), ("T1", "O1", "LINKED_TO")]
    query = RecordQuery.model_validate({"where": [{"inside": {"id": "T1"}}], "limit": 50})

    async def pointers(*reach: str, apps: list[str] | None = None) -> list[str]:
        result = await run_record_query(g, context(*reach), query, apps=apps)
        return [note for note in result.notes if "it links to" in note]

    assert await pointers("tracker", "other") == [policy.INSIDE_ZERO_GUARD.format(record_id="T1", n="2")]
    assert await pointers("tracker", "other", apps=["tracker"]) == await pointers("tracker") == []
    g.links.append(("T1", "P", "LINKED_TO"))
    one = [policy.INSIDE_ZERO_GUARD.format(record_id="T1", n="1")]
    assert await pointers("tracker", "other", apps=["tracker"]) == await pointers("tracker") == one


@pytest.mark.parametrize("first", [True, False], ids=["named first", "named last"])
@pytest.mark.parametrize(("dropped", "apps"), [
    ("zq-out", ["tracker"]), ("zq-closed", None), ("zq-none", None),
], ids=["of an app left out", "closed to the asker", "names nothing"])
async def test_the_pointer_to_links_names_the_record_whose_links_it_counts(
    dropped: str, apps: list[str] | None, first: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    g = tracker()
    g.add(Node("zq-out", "Name of zq-out", connector_id="other"))
    g.add(Node("zq-closed", "Name of zq-closed"), readable=False)
    g.links += [("T1", "P", "LINKED_TO"), ("T1", "E", "LINKED_TO"), ("zq-out", "S1", "LINKED_TO"),
                ("zq-closed", "S1", "LINKED_TO")]

    async def answer(where: dict[str, Any]) -> tuple[Any, str]:
        query = RecordQuery.model_validate({"where": [where], "limit": 50})
        result = await run_record_query(g, context("tracker", "other"), query, apps=apps)
        return result, render(query, result)

    with caplog.at_level(logging.INFO, logger=engine.logger.name):
        result, text = await answer({"field": "parent", "in": [dropped, "T1"] if first else ["T1", dropped]})
    assert result.total == 0 and policy.INSIDE_ZERO_GUARD.format(record_id="T1", n="2") in result.notes
    assert "Within Sub-task one: 0 sub-items found" in text
    # Only the echo of the question holds the id it was asked with, as it does an id that names nothing.
    said = [line for line in text.splitlines() if not line.startswith("Conditions as applied: ")]
    assert not any(dropped in line for line in (*result.notes, *result.not_exact, *said))
    assert_not_logged(caplog.records, dropped)
    # The question the pointer gives finds as many as it says.
    pointed, _ = await answer({"linked_to": {"ids": ["T1"]}})
    assert pointed.matched_ids == {"P", "E"}


def _each_read_counted(g: WorkGraph, monkeypatch: pytest.MonkeyPatch, *, fail_at: int | None = None,
                       error: Exception | None = None) -> tuple[list[str], list[int]]:
    """The reads of one query on ``g`` in order, the one at ``fail_at`` failing, and how many there were when the
    count was finished and its pointer lines began."""
    reads: list[str] = []
    finished: list[int] = []

    def counted(name: str, real: Any) -> Any:  # noqa: ANN401
        async def read(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
            reads.append(name)
            if len(reads) - 1 == fail_at:
                raise error
            return await real(*args, **kw)
        return read

    for name in ("get_knowledge_hub_access_v3", "check_access", "get_record_query_candidates", "get_record_query_rows"):
        monkeypatch.setattr(g, name, counted(name, getattr(g, name)))
    guards = engine._zero_guards

    async def noted(*args: Any, **kw: Any) -> list[str]:  # noqa: ANN401
        finished.append(len(reads))
        return await guards(*args, **kw)

    monkeypatch.setattr(engine, "_zero_guards", noted)
    return reads, finished


@pytest.mark.parametrize("error", [RuntimeError, TimeoutError], ids=["failed", "timed out"])
@pytest.mark.parametrize(("where", "pointer"), [
    ({"inside": {"id": "zq-leaf"}}, policy.INSIDE_ZERO_GUARD.format(record_id="zq-leaf", n="1")),
    ({"linked_to": {"ids": ["zq-epic"]}}, policy.LINKED_ZERO_GUARD.format(record_id="zq-epic", n="1")),
], ids=["links of an inside root", "sub-items of a linked record"])
async def test_a_failed_read_for_a_pointer_costs_the_pointer_and_not_the_answer(
    where: dict[str, Any], pointer: str, error: type[Exception], caplog: pytest.LogCaptureFixture,
) -> None:
    async def answer(fail_at: int | None = None) -> tuple[Any, int, int]:
        g = WorkGraph()
        g.add(Node("zq-epic", "Name of zq-epic", item_type="EPIC"))
        g.add(Node("zq-story", "Name of zq-story", item_type="STORY"), "zq-epic")
        g.add(Node("zq-leaf", "Name of zq-leaf", item_type="STORY"))
        g.add(Node("zq-page", "Name of zq-page", record_type="CONFLUENCE_PAGE", state=None))
        g.links.append(("zq-leaf", "zq-page", "LINKED_TO"))
        with pytest.MonkeyPatch.context() as patch:
            reads, finished = _each_read_counted(g, patch, fail_at=fail_at, error=error("no answer for zq-epic"))
            _, result = await ask(g, [where])
        return result, *finished, len(reads)

    whole, finished, reads = await answer()
    assert whole.total == 0 and pointer in whole.notes and 0 < finished < reads
    # Before the count is finished a failed read, of access or of rows, is never read as "none".
    for fail_at in range(finished):
        with pytest.raises(EntityAccessError):
            await answer(fail_at)
    for fail_at in range(finished, reads):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            result, _, _ = await answer(fail_at)
        assert result == whole.model_copy(update={"notes": [n for n in whole.notes if n != pointer]}), fail_at
        failure_line(caplog.records, "record_query.pointer_not_read", "timeout" if error is TimeoutError else "internal",
                     logging.WARNING, "zq-", handler="_costs_only_its_pointer")


async def test_a_failed_read_leaves_the_other_pointers_said(caplog: pytest.LogCaptureFixture) -> None:
    """An inside pointer and three linked ones in one answer, each read of them failing in turn."""
    named = ["p1", "p2", "p3"]
    query = RecordQuery.model_validate(
        {"where": [{"inside": {"id": "leaf"}}, {"linked_to": {"ids": named}}], "limit": 50})
    lines = [policy.INSIDE_ZERO_GUARD.format(record_id="leaf", n="1"),
             *(policy.LINKED_ZERO_GUARD.format(record_id=name, n="1") for name in named)]

    async def answer(fail_at: int | None = None) -> tuple[Any, int, list[str]]:
        g = WorkGraph()
        for name in ("leaf", "other"):
            g.add(Node(name, name, record_type="CONFLUENCE_PAGE"))
        g.links.append(("leaf", "other", "LINKED_TO"))
        for name in named:
            g.add(Node(name, name, record_type="CONFLUENCE_PAGE"))
            g.add(Node(f"{name}-sub", f"{name}-sub", record_type="CONFLUENCE_PAGE"), name)
        with pytest.MonkeyPatch.context() as patch:
            reads, finished = _each_read_counted(g, patch, fail_at=fail_at, error=RuntimeError("down"))
            result = await run_record_query(g, context("tracker"), query)
        return result, finished[0], reads

    whole, finished, reads = await answer()
    assert [note for note in whole.notes if note in lines] == lines
    lost = []
    for fail_at in range(finished, len(reads)):
        caplog.clear()
        result, _, _ = await answer(fail_at)
        missing = [line for line in lines if line not in result.notes]
        assert result == whole.model_copy(update={"notes": [n for n in whole.notes if n not in missing]}), fail_at
        failure_line(caplog.records, "record_query.pointer_not_read", "internal", logging.WARNING, "down")
        lost.append(missing)
    # Only the one read of the named records themselves is shared, by the linked pointers alone.
    assert all(len(missing) == 1 or missing == lines[1:] for missing in lost), lost
    assert {missing[0] for missing in lost if len(missing) == 1} == set(lines), lost


async def test_each_read_of_a_pointer_gets_the_time_that_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    g, now, given = WorkGraph(), [0.0], []
    g.add(Node("page", "page", record_type="CONFLUENCE_PAGE"))
    g.add(Node("sub", "sub", record_type="CONFLUENCE_PAGE"), "page")

    def slowly(real: Any) -> Any:  # noqa: ANN401
        async def read(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
            given.append((now[0], kw["timeout_seconds"]))
            now[0] += 1
            return await real(*args, **kw)
        return read

    for name in ("get_record_query_candidates", "get_record_query_rows"):
        monkeypatch.setattr(g, name, slowly(getattr(g, name)))
    query = RecordQuery.model_validate({"where": [{"linked_to": {"ids": ["page"]}}], "limit": 50})
    with clock.use_monotonic(lambda: now[0]):
        result = await run_record_query(g, context("tracker"), query, deadline_seconds=100)

    assert policy.LINKED_ZERO_GUARD.format(record_id="page", n="1") in result.notes
    # The named record, its walk and what the walk found: each ends by the question's one deadline.
    ends = [at + timeout for at, timeout in given[-3:]]
    assert len(set(ends)) == 1 and ends[0] == pytest.approx(100 + engine._SERVER_GRACE_SECONDS), given


@pytest.mark.parametrize("described", [False, True], ids=["left out", "named content_state"])
async def test_a_pointer_counts_archived_records_only_when_the_question_does(described: bool) -> None:
    g = WorkGraph()
    for name, state in (("page", None), ("live", "current"), ("old", "archived"), ("leaf", None)):
        g.add(Node(name, name, record_type="CONFLUENCE_PAGE", content_state=state))
    g.children.append(("page", "live"))
    g.attachments.append(("page", "old"))
    g.links += [("leaf", "live", "LINKED_TO"), ("leaf", "old", "LINKED_TO")]
    extra = {"describe": ["content_state"]} if described else {}
    n = "2" if described else "1"

    async def notes(where: dict[str, Any]) -> list[str]:
        query = RecordQuery.model_validate({"where": [where], "limit": 50, **extra})
        return (await run_record_query(g, context("tracker"), query)).notes

    assert policy.LINKED_ZERO_GUARD.format(record_id="page", n=n) in await notes({"linked_to": {"ids": ["page"]}})
    assert policy.INSIDE_ZERO_GUARD.format(record_id="leaf", n=n) in await notes({"inside": {"id": "leaf"}})
    if not described:
        # With nothing but archived records there, there is nothing to point to.
        g.nodes["live"].content_state = "archived"
        for where in ({"linked_to": {"ids": ["page"]}}, {"inside": {"id": "leaf"}}):
            assert not [note for note in await notes(where) if "you can open: use" in note]


@pytest.mark.parametrize(("extra", "n"), [
    ({}, "2"), ({"describe": ["content_state"]}, "4"), ({"group_by": {"field": "content_state"}}, "4"),
], ids=["a condition only", "described", "grouped"])
async def test_a_condition_on_content_state_counts_no_archived_record_in_a_pointer(
    extra: dict[str, Any], n: str,
) -> None:
    """A pointer's question is asked without the other conditions, so a condition on the state brings no archived
    record into its number: only an answer that shows the state does."""
    g = WorkGraph()
    states = {"page": None, "leaf": None, "live": "current", "old1": "archived", "old2": "archived", "unstated": None}
    for name, state in states.items():
        g.add(Node(name, name, record_type="CONFLUENCE_PAGE", content_state=state))
    for name in ("live", "old1", "old2", "unstated"):
        g.children.append(("page", name))
        g.links.append(("leaf", name, "LINKED_TO"))

    async def answer(*where: dict[str, Any]) -> Any:  # noqa: ANN401
        query = RecordQuery.model_validate({"where": where, "limit": 50, **extra})
        return await run_record_query(g, context("tracker"), query)

    current = {"field": "content_state", "in": ["current"]}
    for asked, line, points_to in (
        ({"linked_to": {"ids": ["page"]}}, policy.LINKED_ZERO_GUARD.format(record_id="page", n=n),
         {"inside": {"id": "page", "depth": 1}}),
        ({"inside": {"id": "leaf"}}, policy.INSIDE_ZERO_GUARD.format(record_id="leaf", n=n),
         {"linked_to": {"ids": ["leaf"]}}),
    ):
        assert line in (await answer(asked, current)).notes
        assert (await answer(points_to)).total == int(n)


async def test_pointers_stop_at_the_deadline_and_the_answer_stands(caplog: pytest.LogCaptureFixture) -> None:
    """Three named records with sub-items, and the time used up by each read of their pointers in turn: the next
    record is not started, nor the read of what was found, and only a finished count is said."""
    named = ["p1", "p2", "p3"]
    lines = [policy.LINKED_ZERO_GUARD.format(record_id=name, n="1") for name in named]
    query = RecordQuery.model_validate({"where": [{"linked_to": {"ids": named}}], "limit": 50})

    async def answer(slow_at: int | None = None) -> tuple[Any, int, list[str]]:
        g, now = WorkGraph(), [0.0]
        for name in named:
            g.add(Node(name, name, record_type="CONFLUENCE_PAGE"))
            g.add(Node(f"{name}-sub", f"{name}-sub", record_type="CONFLUENCE_PAGE"), name)
        with pytest.MonkeyPatch.context() as patch, clock.use_monotonic(lambda: now[0]):
            reads, finished = _each_read_counted(g, patch)

            def slowly(real: Any) -> Any:  # noqa: ANN401
                async def read(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
                    at = len(reads)
                    found = await real(*args, **kw)
                    now[0] += 1_000 if at == slow_at else 0
                    return found
                return read

            for name in ("check_access", "get_record_query_candidates", "get_record_query_rows"):
                patch.setattr(g, name, slowly(getattr(g, name)))
            result = await run_record_query(g, context("tracker"), query)
        return result, finished[0], reads

    whole, finished, reads = await answer()
    assert whole.total == 0 and [note for note in whole.notes if note in lines] == lines
    said = []
    for slow_at in range(finished, len(reads)):
        result, _, late = await answer(slow_at)
        shown = [note for note in result.notes if note in lines]
        assert result == whole.model_copy(update={"notes": [n for n in whole.notes if n not in lines or n in shown]})
        assert shown == lines[:len(shown)], slow_at
        assert late[slow_at + 1:] == [], (slow_at, late)  # the read that had started ends, and none starts after it
        said.append(len(shown))
    assert said == sorted(said) and (said[0], said[-1]) == (0, 3), said
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_a_query_run_as_evidence_reads_no_pointer(monkeypatch: pytest.MonkeyPatch) -> None:
    g = WorkGraph()
    g.add(Node("page", "page", record_type="CONFLUENCE_PAGE"))
    g.add(Node("sub", "sub", record_type="CONFLUENCE_PAGE"), "page")
    query = RecordQuery.model_validate({"where": [{"linked_to": {"ids": ["page"]}}], "limit": 50})
    asked = await run_record_query(g, context("tracker"), query)
    reads, finished = _each_read_counted(g, monkeypatch)
    result = await run_record_query(g, context("tracker"), query, pointers=False)
    pointer = policy.LINKED_ZERO_GUARD.format(record_id="page", n="1")
    assert pointer in asked.notes and finished == [] and reads
    assert result.notes == [n for n in asked.notes if n != pointer]


async def test_no_pointer_is_read_once_the_time_is_used_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """The last read of the count itself ends past the deadline: neither pointer starts, and the answer stands."""
    g, now = WorkGraph(), [0.0]
    for name in ("leaf", "other", "page"):
        g.add(Node(name, name, record_type="CONFLUENCE_PAGE"))
    g.add(Node("sub", "sub", record_type="CONFLUENCE_PAGE"), "page")
    g.links.append(("leaf", "other", "LINKED_TO"))
    reads, finished = _each_read_counted(g, monkeypatch)
    guards = engine._zero_guards

    async def late(*args: Any, **kw: Any) -> list[str]:  # noqa: ANN401
        now[0] += 1_000
        return await guards(*args, **kw)

    monkeypatch.setattr(engine, "_zero_guards", late)
    query = RecordQuery.model_validate(
        {"where": [{"inside": {"id": "leaf"}}, {"linked_to": {"ids": ["page"]}}], "limit": 50})
    with clock.use_monotonic(lambda: now[0]):
        result = await run_record_query(g, context("tracker"), query)

    assert (result.total, len(reads)) == (0, finished[0])
    assert not [note for note in result.notes if "you can open: use" in note]


@pytest.mark.parametrize("slow", ["the access check of its links", "the declaration", "the walk"])
async def test_no_step_of_a_pointer_starts_once_the_one_before_used_up_the_time(
    monkeypatch: pytest.MonkeyPatch, slow: str,
) -> None:
    g, now, steps = tracker(), [0.0], []
    g.links = [("S1", "H", "LINKED_TO")]  # its one link is hidden, so the pointer goes on to its sub-items
    guards = engine._zero_guards

    def timed(name: str, step: Any) -> Any:  # noqa: ANN401
        async def run(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
            answer = await step(*args, **kw)
            # The access check of the named record itself is part of its read, not of its links.
            if started and args[-1] != ["S1"]:
                steps.append(name)
                now[0] += 1_000 * (name == slow)
            return answer

        return run

    started = []

    async def begin(*args: Any, **kw: Any) -> list[str]:  # noqa: ANN401
        started.append(True)
        return await guards(*args, **kw)

    async def declared(_ctx: Any, _connector_ids: Any) -> dict[str, ConnectorDeclaration]:  # noqa: ANN401
        return {"tracker": ConnectorDeclaration("tracker", {"TICKET": DeclaredMembership(
            Membership(MembershipKind.PARENT_CHILD), version=1)}, completed_version=1)}

    monkeypatch.setattr(engine, "_zero_guards", begin)
    monkeypatch.setattr(engine, "admit", timed("the access check of its links", engine.admit))
    monkeypatch.setattr(engine, "_count_walk", timed("the walk", engine._count_walk))
    query = RecordQuery.model_validate({"where": [{"linked_to": {"ids": ["S1"]}}], "limit": 50})
    with clock.use_monotonic(lambda: now[0]):
        result = await run_record_query(g, context("tracker"), query, declarations=timed("the declaration", declared))

    assert result.total == 0
    assert steps[-1] == slow, steps
    assert not [note for note in result.notes if "you can open: use" in note]


async def test_a_pointer_over_more_sub_items_than_it_reads_says_at_least() -> None:
    g = WorkGraph()
    g.add(Node("page", "page", record_type="CONFLUENCE_PAGE"))
    for i in range(7):
        g.add(Node(f"c{i}", f"c{i}", record_type="CONFLUENCE_PAGE"), "page")
    query = RecordQuery.model_validate({"where": [{"linked_to": {"ids": ["page"]}}], "limit": 50})

    async def pointer(window: int) -> list[str]:
        return (await run_record_query(g, context("tracker"), query, window=window)).notes

    assert policy.LINKED_ZERO_GUARD.format(record_id="page", n=policy.count_text(7, complete=True)) in await pointer(7)
    assert policy.LINKED_ZERO_GUARD.format(record_id="page", n=policy.count_text(6, complete=False)) in await pointer(6)


async def test_zero_guards_count_only_what_the_asker_can_open() -> None:
    g = tracker()
    g.readable -= {"T1", "T2"}
    _, result = await ask(g, [{"linked_to": {"ids": ["S1"]}}])
    assert not any("sub-items you can open" in n for n in result.notes)
    g = tracker()
    g.links.append(("T1", "P", "LINKED_TO"))
    g.readable.discard("P")
    _, result = await ask(g, [{"inside": {"id": "T1"}}])
    assert not any("links to" in n for n in result.notes)


# ---------------------------------------------------------------- a count that stops before admitting anything


async def test_a_count_stopped_before_it_admitted_anything_states_no_number() -> None:
    g = tracker()
    g.readable = set()
    q = RecordQuery.model_validate({"where": [{"field": "record_type", "in": ["TICKET"]}]})
    result = await run_record_query(g, context("tracker"), q, scan_cap=2, candidate_ceiling=2)
    assert result.stopped_before_any and not result.approximate
    text = render(q, result)
    assert text.splitlines()[0] == policy.STOPPED_BEFORE_ANY_MSG and "(exact)" not in text and "Total" not in text


# ---------------------------------------------------------------- store fragments


@pytest.mark.parametrize("dialect", ["cypher", "aql", "sql"])
def test_the_link_hop_spells_only_a_known_direction(dialect: str) -> None:
    from app.services.graph_db.common import record_query_fragments as fragments

    builder = fragments.hierarchy_fragments_for(fragments.Dialect(dialect))
    texts = {d: builder.walk_link_hop("p", "c", "lk", d) for d in ("out", "in", "any")}
    assert len(set(texts.values())) == 3
    with pytest.raises(ValueError, match="link direction"):
        builder.walk_link_hop("p", "c", "lk", "out) DETACH DELETE (p")


@pytest.mark.parametrize(("dialect", "families", "containment", "contents"), [
    ("cypher", "families", "containment", "content"), ("aql", "families", "containment", "content"), ("sql", "$4", "$5", "$6"),
])
def test_the_parent_read_takes_the_proof(dialect: str, families: str, containment: str, contents: str) -> None:
    from app.modules.retrieval.entity_permissions import AdmittedIds
    from app.services.graph_db.common import record_query_fragments as fragments

    builder = fragments.hierarchy_fragments_for(fragments.Dialect(dialect))
    text = builder.parent_ids("rec", families, containment, contents,
                              admitted=AdmittedIds.for_system_job("o", ["r1"]))
    # The relations arrive as the bound parameter, never spelled into the text.
    assert containment in text and str(fragments.PARENTS_PER_ROW) in text
    assert "PARENT_CHILD" not in text and "ATTACHMENT" not in text
    with pytest.raises(TypeError, match="AdmittedIds"):
        builder.parent_ids("rec", families, containment, contents, admitted=("r1",))  # type: ignore[arg-type]
    proof = AdmittedIds.for_system_job("o", ["r1"])
    for alias, param, relations, content in (("rec) RETURN rec //", families, containment, contents),
                                             ("rec", f"{families}) RETURN 1 //", containment, contents),
                                             ("rec", families, "x OR true", contents),
                                             ("rec", families, containment, f"{contents} OR true")):
        with pytest.raises(ValueError, match="plain identifier"):
            builder.parent_ids(alias, param, relations, content, admitted=proof)


def test_every_dialect_builds_the_family_predicate_the_link_hop_and_the_parent_read() -> None:
    from app.services.graph_db.common import record_query_fragments as fragments

    for dialect in fragments.Dialect:
        assert fragments.hierarchy_fragments_for(dialect) is fragments.fragments_for(dialect)
    assert "jsonb_array_elements($3::jsonb)" in fragments.fragments_for(fragments.Dialect.SQL).same_family("c", "p", "$3")


def test_every_work_root_type_either_has_a_fallback_or_needs_a_declaration() -> None:
    from app.modules.retrieval.record_types import (
        RECORD_TYPES,
        Family,
        fallback_membership,
    )

    fallback = {t for t, spec in RECORD_TYPES.items() if spec.family is Family.WORK and fallback_membership(t)}
    assert fallback == {"TICKET", "CASE", "DEAL"}
    assert all(fallback_membership(t) is None for t in ("ITERATION", "RELEASE", "PROJECT"))


# ---------------------------------------------------------------- the latest months below a record


def _month(n: int) -> str:
    """The month ``n`` months after January 2023."""
    return f"{2023 + n // 12}-{n % 12 + 1:02d}"


def _stories_by_month() -> WorkGraph:
    """An epic with open stories in 25 months, the five oldest the busiest, and a done one in each of 3 older and 3
    later months; it links to all of them."""
    g = WorkGraph()
    g.add(Node("E", "Epic", item_type="EPIC"))
    stories = [(n, k, "open") for n in range(3, 28) for k in range(3 if n < 8 else 1)]
    stories += [(n, 0, "done") for n in (0, 1, 2, 28, 29, 30)]
    for n, k, state in stories:
        created = int(dt.datetime.fromisoformat(f"{_month(n)}-11T00:00:00+00:00").timestamp() * 1000)
        g.add(Node(f"S{n}-{k}", "Story", state=state, updated=created), "E")
        g.links.append(("E", f"S{n}-{k}", "BLOCKS"))
    return g


@pytest.mark.parametrize("below", [
    {"field": "parent", "in": ["E"]}, {"inside": {"id": "E", "depth": 1}}, {"linked_to": {"ids": ["E"]}},
], ids=["parent", "inside", "linked_to"])
async def test_the_latest_months_hold_through_every_condition_the_engine_resolves(below: dict[str, Any]) -> None:
    query = RecordQuery.model_validate({
        "where": [below, {"field": "state_category", "in": ["open"]}], "group_by": {"month": "created"}, "top": 20, "limit": 0,
    })
    query.keep_latest_months()
    result = await run_record_query(_stories_by_month(), context("tracker"), query)
    assert [(x.key, x.count) for x in result.groups] == [(_month(n), 1) for n in range(8, 28)]
    # The months of done stories are no groups: those records do not match.
    assert (result.total, result.other.count, result.other_groups, result.other_groups_at_least) == (35, 15, 5, False)


@pytest.mark.parametrize(("synced", "said"), [(1, [policy.STALE_MEMBERSHIP]), (2, [])])
async def test_groups_within_a_record_whose_membership_awaits_a_full_sync_are_a_lower_bound(synced: int, said: list[str]) -> None:
    async def declared(ctx: Any, connector_ids: Any) -> dict[str, ConnectorDeclaration]:  # noqa: ANN401
        return {"tracker": ConnectorDeclaration("tracker", {"TICKET": DeclaredMembership(
            Membership(MembershipKind.PARENT_CHILD), version=2)}, completed_version=synced)}

    query = RecordQuery.model_validate({
        "where": [{"inside": {"id": "E", "depth": 1}}], "group_by": {"month": "created"}, "top": 20, "limit": 0,
    })
    result = await run_record_query(_stories_by_month(), context("tracker"), query, declarations=declared)
    assert (result.not_exact, result.other_groups, result.other_groups_at_least) == (said, 11, bool(said))


async def test_latest_months_below_a_record_whose_walk_stopped_come_with_a_stopped_count() -> None:
    query = RecordQuery.model_validate({
        "where": [{"inside": {"id": "E", "depth": 1}}], "group_by": {"month": "created"}, "top": 20, "limit": 0,
    })
    query.keep_latest_months()
    result = await run_record_query(_stories_by_month(), context("tracker"), query, walk_node_cap=10)
    assert result.total < 46 and (result.approximate, result.other_groups_at_least) == (True, True)


# ---------------------------------------------------------------- attachments of a record


async def test_attached_to_a_ticket_counts_its_files_and_not_its_sub_items() -> None:
    q, result = await ask(tracker(), [{"attached_to": {"ids": ["E"]}}])
    assert (result.total, ids(result), result.approximate) == (1, {"F"}, False)
    assert "Attached to Checkout epic: 1 file found." in render(q, result)


async def test_attached_to_leaves_out_a_file_the_asker_cannot_open() -> None:
    g = tracker()
    g.add(Node("HF", "secret.pdf", record_type="FILE", state=None), readable=False)
    g.attachments.append(("E", "HF"))
    q, result = await ask(g, [{"attached_to": {"ids": ["E"]}}])
    assert (result.total, ids(result)) == (1, {"F"})
    assert "secret" not in render(q, result)


async def test_attached_to_a_record_the_asker_cannot_open_names_nothing() -> None:
    g = tracker()
    g.add(Node("HF2", "below hidden.pdf", record_type="FILE", state=None), "H")
    q, result = await ask(g, [{"attached_to": {"ids": ["H"]}}])
    assert (result.total, result.rows, result.notes) == (0, [], [])


async def test_attached_to_and_parent_in_on_the_same_ticket_agree_on_its_file() -> None:
    _, attached = await ask(tracker(), [{"attached_to": {"ids": ["E"]}}])
    _, by_parent = await ask(tracker(), [{"field": "parent", "in": ["E"]}, {"field": "record_type", "in": ["FILE"]}])
    # A work root's walk enters work records only, so parent in [E] never lists its file; attached_to does.
    assert ids(attached) == {"F"} and ids(by_parent) == set()


async def test_attached_to_a_record_that_carries_no_attachments_is_refused_with_a_pointer_to_inside() -> None:
    with pytest.raises(QueryNotRunnable, match="use inside"):
        await ask(tracker(), [{"attached_to": {"ids": ["F"]}}])


async def test_attached_to_leaves_out_a_folder_synced_under_the_record() -> None:
    # A folder under a page is a FILE record joined as the page's child, not its attachment.
    g = tracker()
    g.add(Node("PF", "Folder under the epic", record_type="FILE", state=None), "E")
    q, result = await ask(g, [{"attached_to": {"ids": ["E"]}}])
    assert (result.total, ids(result)) == (1, {"F"})
    assert "Folder under" not in render(q, result)


async def test_attached_to_pushes_the_attachment_relation_alone_and_other_walks_both() -> None:
    seen: list[list[str]] = []
    g = tracker()
    real = g.get_record_query_candidates

    async def spy(org_id: str, **kw: Any) -> Any:  # noqa: ANN401
        if "walk" in kw["pushdown"]:
            seen.append(list(kw["pushdown"]["walk"]["containment"]))
        return await real(org_id, **kw)

    g.get_record_query_candidates = spy  # type: ignore[method-assign]
    await ask(g, [{"attached_to": {"ids": ["E"]}}])
    attached, seen[:] = list(seen), []
    await ask(g, [{"inside": {"id": "E", "depth": 1}}])
    assert set(map(tuple, attached)) == {("ATTACHMENT",)}
    assert seen and all(set(c) == {"PARENT_CHILD", "ATTACHMENT"} for c in seen)


async def test_attached_to_with_inside_is_one_walk_too_many() -> None:
    with pytest.raises(QueryNotRunnable):
        await ask(tracker(), [{"attached_to": {"ids": ["E"]}}, {"inside": {"id": "E", "depth": 1}}])
