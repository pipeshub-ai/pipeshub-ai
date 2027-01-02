"""An answer made with ``find_records`` may be read by who can open every record it rests on, listed or only counted.

The rule is asked of the reply itself: leave out one record at a time, and where the reply changes by a letter, the
answer's list must name that record or say that it is not whole. Run over the in-memory graph of the tool's other tests,
with the real engine and access check."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.agent_loop.artifact_provenance import answer_sources_read
from app.models.content_state import ContentState
from app.modules.agents.privacy.ledger import (
    UNNAMED_STATE_KEY,
    LabelLedger,
    bind_ledger,
)
from app.modules.agents.privacy.sources_read import (
    MAX_SOURCES_READ,
    sources_read_of_state,
)
from app.modules.retrieval.record_query import policy
from app.modules.retrieval.record_query.model import PhraseCount
from app.modules.retrieval.record_query.recall import RecallCheck
from app.modules.retrieval.record_query.text_step import TextOutcome
from tests.unit.agents.actions.knowledge_graph.test_find_records_clear_answers import (
    ASSIGNED,
    Asker,
    Graph,
    field,
    uid,
)
from tests.unit.modules.retrieval.record_query_conformance.graph import Node

ARCHIVED = ContentState.ARCHIVED.value


@pytest.fixture
def ask(monkeypatch: pytest.MonkeyPatch) -> Asker:
    """With a text search that finds each phrase in every record it is asked about."""

    async def in_all(text: Any, matches: Any, *_: Any, **__: Any) -> TextOutcome:  # noqa: ANN401
        return TextOutcome(contains=[PhraseCount(phrase=p, count=len(matches), complete=True) for p in text.phrases])

    monkeypatch.setattr(op, "run_text_step", in_all)
    monkeypatch.setattr(op, "_TextSearcher", lambda *_: None)
    return Asker(monkeypatch)


def tracker() -> Graph:
    """Tickets of every kind a figure can speak of: with and without a priority, a due date and an assignee, in a state the
    source maps and in one it doesn't, an archived one, files, an epic with children and a link."""
    g = Graph()
    states = ["not_started", "in_progress", "done", "open", None]
    for i in range(10):
        node = g.add(Node(uid(f"t{i}"), f"Ticket {i}", state=states[i % 5], item_type="BUG" if i % 2 else "TASK",
                          people=[] if i == 3 else [(ASSIGNED, "ann" if i % 3 else "bob")]))
        g.ticket[node.id] = {
            "priority": None if i in (2, 7) else ("HIGH" if i % 2 else "LOW"), "storyPoints": None if i == 4 else i,
            "dueAt": None if i in (1, 5) else 1_700_000_000_000 + i * 86_400_000, "sourceStatus": f"S{i % 4}",
            "labels": ["a", "b"] if i % 4 == 0 else ["a"],
        }
    g.add(Node(uid("old"), "Old ticket", state="open", content_state=ARCHIVED, people=[(ASSIGNED, "ann")]))
    g.ticket[uid("old")] = {"priority": "HIGH"}
    for i in range(2):
        g.add(Node(uid(f"f{i}"), f"File {i}", record_type="FILE", state=None))
    epic = g.add(Node(uid("epic"), "Apollo", item_type="EPIC", state="open"))
    g.children += [(epic.id, uid("t1")), (epic.id, uid("t2"))]
    g.links.append((uid("t5"), uid("t6"), "BLOCKS"))
    return g


async def told(ask: Asker, graph: Graph, args: dict[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    """The reply, and what the list of an answer made with it says."""
    state = {**copy.deepcopy(ask.state), "graph_provider": graph}
    ok, text = await op.execute_find_records(state, **copy.deepcopy(args))
    state["all_tool_results"] = [{"tool_name": "knowledgegraph__find_records", "status": "success" if ok else "error"}]
    read = answer_sources_read(state)
    assert read.pop("callsCounted") is True
    return ok, text, read


def closed(graph: Graph, record_id: str) -> Graph:
    left = copy.deepcopy(graph)
    left.readable.discard(record_id)
    return left


HIGH = field("priority", "HIGH")
NAMED: dict[str, dict[str, Any]] = {
    "a total": {"where": [HIGH]},
    "a total and no row": {"where": [HIGH], "limit": 0},
    "everything": {"limit": 0},
    "a none beside records without the value": {"where": [field("priority", "LOWEST")]},
    "a condition turned round": {"where": [{"not": HIGH}], "limit": 0},
    "records without a value": {"where": [{"field": "due", "missing": True}], "limit": 1},
    "groups": {"where": [field("record_type", "TICKET")], "group_by": {"field": "priority"}, "limit": 0},
    "fewer groups than there are": {"group_by": {"field": "source_status"}, "top": 1, "limit": 0},
    "groups of a list": {"group_by": {"field": "labels"}, "limit": 0},
    "groups by person": {"group_by": {"person_role": "assignee"}, "limit": 0},
    "months": {"group_by": {"month": "due"}, "limit": 0},
    "a sum": {"aggregate": {"op": "sum", "field": "points"}, "limit": 0},
    "an average by group": {"aggregate": {"op": "avg", "field": "points"}, "group_by": {"field": "priority"}, "limit": 0},
    "the largest": {"aggregate": {"op": "max", "field": "points"}, "limit": 0},
    "the values of a field": {"describe": ["priority", "state_category"], "limit": 0},
    "archived ones shown": {"describe": ["content_state"], "limit": 0},
    "a state of work": {"where": [field("state_category", "done")], "limit": 0},
    "open, with the states it leaves out": {"where": [field("state_category", "open")], "limit": 0},
    "issues, with the tickets of other types": {"where": [field("item_type", "ISSUE")], "limit": 0},
    "issues that are open, with what both leave out": {
        "where": [field("item_type", "ISSUE"), field("state_category", "open")], "limit": 0},
    "issues that are done, with tickets of other types in no known state": {
        "where": [field("item_type", "ISSUE"), field("state_category", "done")], "limit": 0},
    "one of two": {"where": [{"any_of": [HIGH, field("item_type", "TASK")]}], "limit": 0},
    "by the asker's id": {"where": [{"person": {"role": "assignee", "ids": ["ann"]}}], "limit": 0},
    "nobody in a role": {"where": [{"person": {"role": "assignee", "missing": True}}], "limit": 0},
    "by a person's name": {"where": [{"person": {"role": "assignee", "name": "Ann Lee"}}], "limit": 0},
    "by a source": {"where": [field("source", "TRACKER")], "limit": 0},
    "a phrase among the matches": {"where": [HIGH], "text": {"phrases": ["apollo"]}, "limit": 0},
    "a second page": {"where": [field("record_type", "TICKET")], "sort": "due asc", "limit": 2},
}
UNNAMED: dict[str, dict[str, Any]] = {
    "what lies within a record": {"where": [{"inside": {"id": uid("epic")}}]},
    "a record's children": {"where": [field("parent", uid("epic"))]},
    "records with no parent": {"where": [{"field": "parent", "missing": True}], "limit": 0},
    "groups by parent": {"group_by": {"field": "parent"}, "limit": 0},
    "what a record links to": {"where": [{"linked_to": {"ids": [uid("t5")]}}]},
    "a none about a link": {"where": [{"linked_to": {"ids": [uid("epic")]}}]},
    "organisations": {"group_by": {"organization": True}, "limit": 0},
    "a person with nothing that matches": {"where": [{"person": {"role": "assignee", "name": "Bob Ray"}}, field("item_type", "EPIC")]},
    "a person who need not be on a match": {"where": [{"not": {"person": {"role": "assignee", "name": "Bob Ray"}}}], "limit": 0},
    "an id that names no member": {"where": [{"person": {"role": "assignee", "ids": ["zed"]}}]},
    "a none about the asker": {"where": [{"person": {"role": "assignee", "ids": ["me"]}}]},
}


@pytest.mark.parametrize("args", NAMED.values(), ids=list(NAMED))
async def test_the_answer_names_every_record_whose_loss_would_change_the_reply(ask: Asker, args: dict[str, Any]) -> None:
    g = tracker()
    ok, text, read = await told(ask, g, args)
    assert ok, text
    changed = {i for i in g.nodes if (await told(ask, closed(g, i), args))[1] != text}
    assert changed and changed <= set(read["recordIds"])


@pytest.mark.parametrize("args", NAMED.values(), ids=list(NAMED))
async def test_what_it_only_counted_is_named_apart_and_nothing_else_is(ask: Asker, args: dict[str, Any]) -> None:
    g = tracker()
    g.add(Node(uid("hidden"), "Not for the asker", state="open"), readable=False)
    _, text, read = await told(ask, g, args)
    assert read["complete"] is True, text
    listed = {i for i in g.nodes if i in text}
    assert set(read["recordIds"]) - set(read.get("tallied", ())) == listed and uid("hidden") not in read["recordIds"]
    if args.get("limit") == 0:
        assert read["tallied"] == read["recordIds"]


@pytest.mark.parametrize("args", UNNAMED.values(), ids=list(UNNAMED))
async def test_a_reply_that_tells_more_than_the_rows_say_is_not_whole(ask: Asker, args: dict[str, Any]) -> None:
    ok, _, read = await told(ask, tracker(), args)
    assert ok and read["complete"] is False


async def test_a_none_with_no_figure_beside_it_rests_on_nothing(ask: Asker) -> None:
    _, text, read = await told(ask, tracker(), {"where": [field("record_type", "MAIL")]})
    assert op.NO_MATCHES_MSG in text and read == {"recordIds": [], "complete": True}


async def test_a_none_beside_records_nobody_could_judge_names_them(ask: Asker) -> None:
    def files() -> Graph:
        g = tracker()
        g.carriers = {node.connector_id: frozenset({f"TICKET:{ASSIGNED}"}) for node in g.nodes.values()}
        return g

    args = {"where": [{"person": {"role": "assignee", "missing": True}}, field("record_type", "FILE")]}
    _, text, read = await told(ask, files(), args)
    assert text.startswith(f"Total: 0 matching records you can open ({policy.ROLES_NOT_JUDGED})")
    changed = {i for i in files().nodes if (await told(ask, closed(files(), i), args))[1] != text}
    assert changed == {uid("f0"), uid("f1")} == set(read["recordIds"]) and read["complete"] is True


async def test_a_record_that_is_in_no_figure_is_not_named(ask: Asker) -> None:
    _, _, read = await told(ask, tracker(), {"where": [HIGH, field("item_type", "BUG")]})
    assert uid("t0") not in read["recordIds"] and uid("t1") in read["recordIds"]


async def test_the_archived_ones_and_the_states_left_out_are_named(ask: Asker) -> None:
    _, text, read = await told(ask, tracker(), {"where": [field("state_category", "open")], "limit": 0})
    assert "1 archived record is not counted" in text and "Left out: " in text
    assert {uid("old"), uid("t0"), uid("t1")} <= set(read["tallied"])


async def test_a_count_that_stopped_early_is_not_whole(ask: Asker, monkeypatch: pytest.MonkeyPatch) -> None:
    run = op.run_record_query

    async def of_three(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
        return await run(*args, **{**kw, "scan_cap": 3})

    monkeypatch.setattr(op, "run_record_query", of_three)
    for where in ([field("record_type", "TICKET")], []):
        _, text, read = await told(ask, tracker(), {"where": where, "limit": 0})
        assert text.startswith("Total: at least ") and read["complete"] is False


@pytest.mark.parametrize(("line", "whole"), [
    (policy.COMMENTERS_NOT_ALL_READ, True), (policy.ROLES_STILL_CHECKED, True), (policy.ROLES_NOT_JUDGED, True), (policy.UNDECLARED_ZERO, False), ("a new line", False),
])
async def test_what_withholds_exact_must_say_what_it_rests_on(
    ask: Asker, monkeypatch: pytest.MonkeyPatch, line: str, whole: bool,
) -> None:
    from app.modules.retrieval.record_query import engine

    monkeypatch.setattr(engine, "_partly_written_roles", lambda *_, **__: [line])
    _, text, read = await told(ask, tracker(), {"where": [HIGH], "limit": 0})
    assert line in text and read["complete"] is whole


async def test_a_note_nobody_accounted_for_is_not_whole(ask: Asker, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.retrieval.record_query import engine

    monkeypatch.setattr(engine, "_notes", lambda *_, **__: ["A line of an extension."])
    _, _, read = await told(ask, tracker(), {"where": [HIGH], "limit": 0})
    assert read["complete"] is False


@pytest.mark.parametrize("left", [0, 1])
async def test_more_records_than_an_answer_can_list_are_not_named_at_all(ask: Asker, left: int) -> None:
    g = Graph()
    for i in range(MAX_SOURCES_READ + left):
        g.add(Node(f"r{i}", f"Ticket {i}"))
    _, _, read = await told(ask, g, {"limit": 1})
    assert read["complete"] is (left == 0)
    assert len(read["recordIds"]) == (1 if left else MAX_SOURCES_READ)


async def test_two_questions_that_are_too_many_together_keep_what_was_shown(ask: Asker) -> None:
    g = Graph()
    for i in range(1500):
        g.add(Node(f"a{i}", f"A {i}", item_type="BUG"))
        g.add(Node(f"b{i}", f"B {i}", item_type="TASK"))
    state = {**ask.state, "graph_provider": g}
    for kind in ("BUG", "TASK"):
        assert (await op.execute_find_records(state, where=[field("item_type", kind)], limit=1))[0]
    read = sources_read_of_state(state)
    assert read is not None and read["complete"] is False and {i[0] for i in read["recordIds"]} == {"a", "b"}


async def test_every_possible_match_is_named_also_those_past_the_ones_shown(
    ask: Asker, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [{"_key": f"p{i}", "recordName": f"Possible {i}", "recordType": "TICKET"} for i in range(op.MAX_POSSIBLE_SHOWN + 3)]

    async def recall(*_: Any, **__: Any) -> RecallCheck:  # noqa: ANN401
        return RecallCheck(ran=True, possible=rows)

    monkeypatch.setattr(op, "finish_recall", recall)
    monkeypatch.setattr(op.judge_module, "JUDGE_ENABLED", False)
    _, text, read = await told(ask, tracker(), {"where": [HIGH], "limit": 0})
    assert f"could not confirm: {len(rows)} " in text and read["complete"] is True
    assert {r["_key"] for r in rows} <= set(read["recordIds"])


@pytest.mark.parametrize("fails", ["engine", "refusal", "cancelled"])
async def test_a_call_that_does_not_come_to_its_end_is_not_whole(
    ask: Asker, monkeypatch: pytest.MonkeyPatch, fails: str,
) -> None:
    import asyncio

    error = {"engine": op.EntityAccessError("down"), "refusal": op.QueryNotRunnable("too broad"),
             "cancelled": asyncio.CancelledError()}[fails]

    async def stops(*_: Any, **__: Any) -> Any:  # noqa: ANN401
        raise error

    monkeypatch.setattr(op, "run_record_query", stops)
    state = {**ask.state, "graph_provider": tracker()}
    try:
        ok, _ = await op.execute_find_records(state, where=[HIGH])
        assert ok is False
    except asyncio.CancelledError:
        assert fails == "cancelled"
    assert state[UNNAMED_STATE_KEY] is True


async def test_archived_records_a_ranking_leaves_out_are_named(ask: Asker, monkeypatch: pytest.MonkeyPatch) -> None:
    g = tracker()

    async def ranked(*_: Any, **__: Any) -> TextOutcome:  # noqa: ANN401
        return TextOutcome(ranked=[uid("t1"), uid("old")])

    monkeypatch.setattr(op, "run_text_step", ranked)
    _, text, read = await told(ask, g, {"text": {"about": "apollo"}})
    assert "Archived records are not listed" in text
    assert read == {"recordIds": sorted([uid("t1"), uid("old")]), "complete": True, "tallied": [uid("old")]}


async def test_the_label_names_what_the_list_does(ask: Asker) -> None:
    class Ledger(LabelLedger):
        labels = True

        def __init__(self) -> None:
            self.records: set[str] = set()

        def shown(self, *, records: Any = (), **_: Any) -> None:  # noqa: ANN401
            self.records |= set(records)

    with bind_ledger(ledger := Ledger()):
        _, _, read = await told(ask, tracker(), {"where": [HIGH], "limit": 0})
    assert ledger.records == set(read["recordIds"]) and len(ledger.records) > 5
