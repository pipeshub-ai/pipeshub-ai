"""``find_records`` cut short (``docs/record-query.md``, "Result"): each question is asked once in peace, and then again for every
place where it can be cut: the time of the question over after each read of the store, that read failing, and each of its counts
stopped, before the first record and after some.

What was cut short may leave things out. It never tells what it did not find as what is not there: every line is one the whole
answer has too, or says itself that it is not the whole, and a count that stopped is never called exact."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import people_named, record_words
from app.agents.actions.knowledge_graph.ops import record_attributes as attributes
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import EntityAccessError
from app.modules.retrieval.lexical_search import LexicalHit, LexicalSearchResult
from app.modules.retrieval.record_query import engine, policy
from app.services.graph_db.common.record_query_rows import RecordCandidates
from app.utils import clock
from tests.unit.agents.actions.knowledge_graph.test_find_records_attributes import (
    _find,
    world,  # noqa: F401 -- a fixture
)
from tests.unit.agents.actions.knowledge_graph.test_find_records_words import (
    JIRA,
    OUTSIDERS,
    PEOPLE,
    TODAY,
    WEB,
    _named_only_by_an_unseen_ticket,
    _ticket,
    assignee,
    is_no_count,
    tracker,  # noqa: F401 -- a fixture
)
from tests.unit.agents.actions.knowledge_graph.test_find_records_words import (
    field as words,
)
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state
from tests.unit.modules.retrieval.test_record_query_attributes import (
    POINTS,
    SEVERITY,
    _day,
    _row,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from app.modules.retrieval.record_query.model import RecordQueryResult
    from tests.unit.agents.actions.knowledge_graph.test_find_records_words import (
        Tracker,
    )

READS = ("get_record_query_candidates", "get_record_query_rows", "get_nodes_by_field_in", "find_users", "find_people", "find_named_nodes",
         "get_person_nodes", "get_role_carriers", "backfill_role_carriers")
CHECKS = ((engine, "admitted_node_ids"), (access_module, "admitted_node_ids"), (engine, "readable_people"), (people_named, "readable_people"))


@dataclass
class Cut:
    """Where a question is cut short, and what it read and counted."""

    late_after: int | None = None       # the time is over once so many reads are done
    failing: int | None = None          # this read fails
    counts: dict[int, int] = field(default_factory=dict)     # a count, by its place, and how many candidates it may read
    reads: list[str] = field(default_factory=list)
    results: list[RecordQueryResult] = field(default_factory=list)
    started: int = 0
    asked: RecordQueryResult | None = None      # the count of the question itself

    @property
    def is_late(self) -> bool:
        return self.late_after is not None and len(self.reads) >= self.late_after


@pytest.fixture
def cuts(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Cut]:
    """Watches a graph. Called with it for the next question: where to cut it."""
    at, now = Cut(), clock.monotonic
    monkeypatch.setattr(clock, "monotonic", lambda: now() + 3_600.0 * at.is_late)
    watched: set[int] = set()

    def counted(name: str, read: Callable[..., Any], failure: type[Exception] = ConnectionError) -> Callable[..., Any]:
        async def reading(*args: Any, **kw: Any) -> Any:  # noqa: ANN401
            at.reads.append(name)
            if len(at.reads) == at.failing:
                raise failure("the store is down")
            if name == "readable_people" and at.is_late:      # the time ended while they were looked at
                return [False] * len(args[2]), False
            stops = at.counts.get(at.started)
            return RecordCandidates([], capped=True) if stops == 0 and name == "get_record_query_candidates" else await read(*args, **kw)
        return reading

    for module, name in CHECKS:
        monkeypatch.setattr(module, name, counted(name, getattr(module, name), EntityAccessError))
    run = op.run_record_query

    async def count(*args: Any, **kw: Any) -> RecordQueryResult:  # noqa: ANN401
        at.started += 1
        stops = at.counts.get(at.started)
        cap = {} if stops is None else {"scan_cap": max(stops, 1), "candidate_ceiling": max(stops, 1), "until_deadline": False}
        found = await run(*args, **{**kw, "window": 1, **cap})
        at.results.append(found)
        if kw.get("pointers", True):
            at.asked = found
        return found

    monkeypatch.setattr(op, "run_record_query", count)
    monkeypatch.setattr(attributes, "run_record_query", count)

    def watch(graph: Any, **where: Any) -> Cut:  # noqa: ANN401
        nonlocal at
        if id(graph) not in watched:
            watched.add(id(graph))
            for name in READS:
                if hasattr(graph, name):
                    monkeypatch.setattr(graph, name, counted(name, getattr(graph, name)))
        at = Cut(**where)
        return at

    return watch


def everywhere(whole: Cut) -> Iterator[dict[str, Any]]:
    for read in range(1, len(whole.reads) + 1):
        yield {"late_after": read}
        yield {"failing": read}
    for count in range(1, len(whole.results) + 1):
        yield from ({"counts": {count: stops}} for stops in (0, 1, 2, 4))


# A line that says itself that it is not the whole, or that nothing is told of what there is.
NOT_THE_WHOLE = re.compile(r"at least|approximate|not (?:a )?confirmed|could not be|stopped|not checked|in the time there was|before the time ran out|I found no record|neither a match nor a miss")
TELLS_NOTHING_THERE_IS = re.compile("|".join((
    "Conditions as applied", 'Person "[^"]*" is', 'The name "[^"]*" fits several people', "Attribute ", "Relative dates read", "Recall check", "text is matched against",
    '"[^"]*" is not a declared field', "Text ranking did not run", "Too many matching passages", "Nothing was counted, so this is not a zero", "To find records whose text", "For open, unfinished or finished work",
    r"- \{",                                       # a record, listed: that is one
    r"You hold a role on \d+ records",             # said only after a count that came to its end: see EXACT
    r"Containers inside the asked one",
)))
# Lines of the count alone: right when it came to its end, also where the whole answer gives no number.
COUNTED = re.compile(r"Not matched, because|Included because|Records \d+-\d+ of|Ranked by|Contains |Person \S+ is not a member's id, and this query matched nothing")
EXACT = (op.NO_MATCHES_MSG, op.CALLER_HOLDS_NONE_MSG, "(exact)", "exact counts", "You hold a role", "is not a member's id", "None of the matches has")


def unfounded(whole: str, cut: str, at: Cut) -> list[str]:
    """The lines of a cut answer that tell more than was found out."""
    lines, known = cut.splitlines(), set(whole.splitlines())
    if whole.startswith("No record you can open names anybody as"):
        known |= {x for x in lines if x.startswith("I do not know a person")}      # looked for to the end, and true of anybody
    said = [x for x in lines if x not in known and not NOT_THE_WHOLE.search(x) and not TELLS_NOTHING_THERE_IS.match(x)]
    if at.asked is not None and at.asked.complete:
        return [x for x in said if not COUNTED.match(x)]
    return said + [x for x in lines if any(words in x for words in EXACT)]


async def check(cuts: Callable[..., Cut], graph: Any, ask: Callable[[], Any]) -> int:  # noqa: ANN401
    """Cuts the question wherever it can be cut. How many answers were not the whole one."""
    whole = cuts(graph)
    ok, text = await ask()
    assert ok and (whole.asked is None or whole.asked.complete), text
    other = 0
    for where in everywhere(whole):
        at = cuts(graph, **where)
        ok, cut = await ask()
        other += cut != text
        if ok or cut != op.LOOKUP_FAILED_MSG:
            assert not (bad := unfounded(text, cut, at)), f"{where} of {whole.reads}\n{bad}\n--- cut\n{cut}\n--- whole\n{text}"
    return other


# ---- a small tracker ------------------------------------------------------------------------------------------------------


def person(**who: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"person": who}


LOW, VAULT = words("priority", "LOW"), words("component", "vault")
QUESTIONS: dict[str, dict[str, Any]] = {
    "me": {"where": [person(ids=["me"])]}, "me by name": {"where": [person(name="me")]}, "mine, low": {"where": [person(ids=["me"]), LOW]},
    "mine by name, low": {"where": [person(name="me"), LOW]}, "mine as reviewer": {"where": [person(role="reviewer", name="me")]}, "not mine": {"where": [{"not": person(ids=["me"])}]},
    "one person": {"where": [assignee("Ann Lee")]}, "one person, low": {"where": [assignee("Ann Lee"), LOW]}, "two people": {"where": [assignee("Dana")]},
    "not two people": {"where": [{"not": assignee("Dana")}]}, "a name nobody has": {"where": [assignee("Zoe")]}, "a role nobody has": {"where": [person(role="reviewer", name="Ann Lee")]},
    "an id": {"where": [person(ids=["u-sam"])]}, "an id, low": {"where": [person(ids=["u-sam"]), LOW]}, "two ids, low": {"where": [person(ids=["u-sam", "u-ann"]), LOW]},
    "an outsider's id, a component": {"where": [person(ids=["p-rhea"]), VAULT]},
    "an id nobody has": {"where": [person(ids=["u-nobody"])]}, "not an id nobody has": {"where": [{"not": person(ids=["u-nobody"])}]}, "not an id": {"where": [{"not": person(ids=["u-sam"])}]},
    "a status": {"where": [words("status", "Todo")]}, "a status nobody has": {"where": [words("status", "Parked")]}, "one of two": {"where": [words("status", "Todo", "Parked")]},
    "not a label": {"where": [{"not": words("labels", "apis")}]}, "a component": {"where": [VAULT]}, "high and a component": {"where": [words("priority", "HIGH"), VAULT]},
    "a team": {"where": [words("container", "Web platform")]}, "a team nobody has": {"where": [words("container", "Webb")]}, "a team, low": {"where": [words("container", "Web platform"), LOW]},
    "by team": {"group_by": {"field": "container"}, "limit": 0}, "by person": {"group_by": {"by_person": True}, "limit": 0}, "by status": {"group_by": {"field": "status"}, "limit": 0},
    "by parent": {"group_by": {"field": "parent"}, "limit": 0}, "of a parent": {"where": [words("parent", "t7")]}, "inside": {"where": [{"inside": {"id": "t7"}}]}, "inside a leaf": {"where": [{"inside": {"id": "t1"}}]},
    "linked": {"where": [{"linked_to": {"ids": ["t7"]}}]}, "nobody": {"where": [person(role="assignee", missing=True)]}, "overdue": {"where": [{"field": "due", "to": "today-1d"}]},
    "open": {"where": [words("state_category", "open")]}, "values": {"describe": ["status", "labels"], "limit": 0}, "two a page": {"limit": 2}, "oldest": {"sort": "oldest", "limit": 3},
    "points": {"where": [words("priority", "HIGH")], "aggregate": {"op": "sum", "field": "points"}, "limit": 0},
    "a phrase": {"where": [words("priority", "HIGH")], "text": {"about": "keys", "phrases": ["old vault key"]}}, "a phrase, low": {"where": [LOW, VAULT], "text": {"about": "keys", "phrases": ["old vault key"]}},
}


def _late_ticket() -> dict[str, Any]:
    """The oldest ticket: whatever is cut short has not read it. It has every word, role and link the other tickets lack."""
    ticket = _ticket(11, WEB, ("OPEN", "Parked", "open"), "LOW", "u-ann", labels=("apis",), due=-1, parent="t7", created=500)
    ticket["ticket"].update(components=["vault"], storyPoints=8)
    ticket["connectorId"], ticket["connectorName"] = JIRA, "JIRA"
    ticket["people"] += [{"role": role, "id": who, "collection": "users", "name": PEOPLE[who][0], "email": PEOPLE[who][1]}
                         for role, who in (("REVIEWED_BY", "u-ann"), ("REVIEWED_BY", "u-zoe"), ("ASSIGNED_TO", "u-zoe"), ("ASSIGNED_TO", "u-nobody"), ("ASSIGNED_TO", "u-sam"))]
    ticket["links"] = [{"id": "t7", "relation": "RELATED", "direction": "out"}]
    return ticket


@pytest.mark.parametrize("late", [False, True], ids=["as it is", "with a late ticket"])
@pytest.mark.parametrize("name", QUESTIONS)
async def test_nothing_is_told_as_absent_that_was_not_looked_for_to_the_end(
    tracker: Tracker, cuts: Callable[..., Cut], monkeypatch: pytest.MonkeyPatch, name: str, late: bool,  # noqa: F811
) -> None:
    monkeypatch.setitem(PEOPLE, "p-rhea", ("Rhea", "rhea@y.io"))
    tracker.rows[1]["people"].append({"role": "REPORTED_BY", "id": "p-rhea", "collection": OUTSIDERS, "name": "Rhea", "email": "rhea@y.io"})
    if late:
        for i, who in (("u-zoe", ("Zoe", "zoe@x.io")), ("u-nobody", ("Nia Body", "nia@x.io"))):
            monkeypatch.setitem(PEOPLE, i, who)
        tracker.rows.append(_late_ticket())
        tracker.readable.add("t11")
    for row in tracker.rows:
        row["virtualRecordId"] = f"v-{row['_key']}"
    search = MagicMock()
    search.vector_db_service.exact_search_max_points = MagicMock(return_value=100)

    async def points(*_: Any) -> int:  # noqa: ANN401
        return 1

    async def lexical(asked: list[str], *_: Any, virtual_record_ids: list[str], **__: Any) -> LexicalSearchResult:  # noqa: ANN401
        return LexicalSearchResult([[LexicalHit("v-t11", "the old vault key", 1.0)] if "v-t11" in virtual_record_ids else []], [False])

    async def by_meaning(**_: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"status": "success", "searchResults": [{"metadata": {"recordId": "t11", "virtualRecordId": "v-t11"}, "content": "the old vault key"}] * late}

    search.count_record_points, search.search_lexical, search.search_with_filters = points, lexical, by_meaning
    asked = {"limit": 50, **QUESTIONS[name]}

    async def ask() -> tuple[bool, str]:
        state = {**_state(), "graph_provider": tracker, "org_id": "org", "user_id": "ann", "user_email": "ann.lee@x.io",
                 "current_time": f"{TODAY}T12:00:00+00:00", "timezone": "UTC", **({"retrieval_service": search} if "text" in asked else {})}
        return await op.execute_find_records(state, **asked)

    assert await check(cuts, tracker, ask) > 0


@pytest.mark.parametrize("where", [[person(ids=["me"])], [person(name="me")], [person(ids=["me"]), LOW], [person(name="me"), LOW]], ids=str)
async def test_a_question_about_the_asker_that_stopped_is_not_answered_with_none(
    tracker: Tracker, cuts: Callable[..., Cut], where: list[dict[str, Any]],  # noqa: F811
) -> None:
    """Whom "me" means is no secret, so the stop is told, and neither "none" nor "you hold no role" is."""
    state = {**_state(), "graph_provider": tracker, "org_id": "org", "user_email": "ann.lee@x.io"}
    at = cuts(tracker, counts={1: 0})
    ok, text = await op.execute_find_records(state, where=where, limit=5)
    assert ok and text.splitlines()[0] == policy.STOPPED_BEFORE_ANY_MSG and at.asked.stopped_before_any
    assert op.PAGE_STOPPED_NO_CURSOR_MSG in text and "More records" not in text
    assert not any(words in text for words in EXACT)


# ---- ids ------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("around", [
    lambda i: [person(ids=[i])], lambda i: [person(ids=[i]), LOW], lambda i: [{"not": person(ids=[i])}], lambda i: [person(ids=["me", i]), VAULT],
    lambda i: [person(ids=["u-sam", i]), VAULT], lambda i: [{"entity": {"type": "person", "id": i}}], lambda i: [{"any_of": [person(ids=[i]), VAULT]}],
], ids=["alone", "with another condition", "not", "beside me", "beside a known one", "as an entity", "any_of"])
@pytest.mark.parametrize("unseen", ["u-omar", "p-heron"], ids=["a member", "an outsider with the address of a member"])
async def test_an_id_only_unseen_records_have_reads_as_one_nobody_has_wherever_the_question_is_cut(
    tracker: Tracker, cuts: Callable[..., Cut], monkeypatch: pytest.MonkeyPatch, unseen: str, around: Callable[[str], list[dict[str, Any]]],  # noqa: F811
) -> None:
    """That the look-up of an id stopped, or took too long, would tell that there is such an id."""
    _named_only_by_an_unseen_ticket(tracker, monkeypatch, "p-heron", "Night Heron", "dana.fox@x.io")

    async def ask(who: str, **where: Any) -> tuple[Cut, str]:  # noqa: ANN401
        state = {**_state(), "graph_provider": tracker, "org_id": "org", "user_email": "ann.lee@x.io"}
        at = cuts(tracker, **where)
        ok, text = await op.execute_find_records(state, where=around(who), limit=50)
        return at, text.replace(who, "<id>") if ok else op.LOOKUP_FAILED_MSG

    whole, nobody = await ask("u-nobody")
    assert nobody.startswith('I do not know the id "<id>": I found no record you can open that has it.') and is_no_count(nobody)
    told = {nobody, *[(await ask("u-nobody", **where))[1] for where in everywhere(whole) if "failing" not in where]}
    assert all(text.startswith("I do not know the id ") for text in told), told
    whole, text = await ask(unseen)
    assert text == nobody
    for where in everywhere(whole):
        at, text = await ask(unseen, **where)
        assert text in ({*told, op.LOOKUP_FAILED_MSG} if "failing" in where else told), (where, at.reads, text)


async def test_an_id_the_asker_knows_is_not_called_unknown_because_the_count_took_all_the_time(
    tracker: Tracker, cuts: Callable[..., Cut], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """Time is kept for the look at the ids: what was given to the count, and what was left when it had used it up."""
    given: list[float] = []
    run = op.run_record_query

    async def counted(*args: Any, **kw: Any) -> RecordQueryResult:  # noqa: ANN401
        given.append(kw["deadline_seconds"])
        return await run(*args, **kw)

    monkeypatch.setattr(op, "run_record_query", counted)
    state = {**_state(), "graph_provider": tracker, "org_id": "org", "user_email": "ann.lee@x.io"}
    for where, kept in (([person(ids=["u-sam"]), LOW], record_words.ADVICE_SECONDS), ([person(ids=["me"]), LOW], 0), ([assignee("Sam"), LOW], 0)):
        given.clear()
        cuts(tracker, counts={1: 0})
        ok, text = await op.execute_find_records(state, where=where, limit=50)
        assert ok and text.startswith(policy.STOPPED_BEFORE_ANY_MSG), text
        assert given[0] == pytest.approx(engine.DEADLINE_SECONDS - kept, abs=2)
    # One that takes all it is given leaves the next its share.
    given.clear()
    cuts(tracker)
    ok, text = await op.execute_find_records(state, where=[person(ids=["u-omar", "u-sam"]), VAULT], limit=50)
    assert ok and text.startswith('I do not know the id "u-omar":'), text
    assert given[1:] == [pytest.approx(engine.DEADLINE_SECONDS / 2, abs=2), pytest.approx(engine.DEADLINE_SECONDS, abs=2)]


# ---- custom fields --------------------------------------------------------------------------------------------------------


HIGH, HIGHEST_POINTS = {"field": "priority", "in": ["HIGH"]}, {"field": POINTS, "from": 100}
OF_CUSTOM_FIELDS: dict[str, dict[str, Any]] = {
    "a value": {"where": [{"field": SEVERITY, "in": ["High"]}]}, "a value nobody has": {"where": [{"field": SEVERITY, "in": ["high"]}]}, "not a value": {"where": [{"not": {"field": SEVERITY, "in": ["High"]}}]},
    "two that never meet": {"where": [{"field": SEVERITY, "in": ["Low"]}, HIGH]}, "a number nobody has": {"where": [HIGHEST_POINTS]}, "no value": {"where": [{"field": SEVERITY, "missing": True}], "limit": 0},
    "values by name": {"describe": ["severity"], "limit": 0}, "values by key": {"describe": [SEVERITY], "limit": 0}, "a range": {"where": [HIGH], "describe": [POINTS], "limit": 0},
    "by value": {"group_by": {"field": SEVERITY}, "limit": 0}, "a sum": {"where": [HIGH], "aggregate": {"op": "sum", "field": POINTS}, "limit": 0},
}


@pytest.mark.parametrize("late", [False, True], ids=["as it is", "with a late ticket"])
@pytest.mark.parametrize("name", OF_CUSTOM_FIELDS)
async def test_what_custom_fields_hold_is_not_told_as_all_there_is_when_it_was_cut_short(
    world: dict[str, Any], cuts: Callable[..., Cut], name: str, late: bool,  # noqa: F811
) -> None:
    # A few tickets are enough: each is read by itself, and the question is asked anew for every one. The last is the oldest.
    rows = [r for r in world["provider"].rows if not "r011" < r["_key"] < "r023"]
    world["provider"].rows = [*rows[:-1], _row(23, {SEVERITY: "high", POINTS: 200}, due=_day("2026-12-01"))] if late else rows
    assert await check(cuts, world["provider"], lambda: _find(world, **OF_CUSTOM_FIELDS[name])) > 0


async def test_the_range_of_a_custom_field_read_so_far_is_said_to_be_that(world: dict[str, Any], cuts: Callable[..., Cut]) -> None:  # noqa: F811
    cuts(world["provider"], counts={2: 1})
    ok, text = await _find(world, where=[HIGH], describe=[POINTS], limit=0)
    assert ok and "at least 1 matches hold a value; from 3 to 3, among the records read in the time there was" in text, text
