"""``find_records`` as the one listing tool (``docs/record-query.md``):
people by name, email or ``me`` found as ``find_records_by_person``
finds them, the ``mentions`` gate, and the three merged tools' old names
routed to the equivalent query."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import merged_listings
from app.agents.actions.knowledge_graph.ops import people as people_op
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.actions.knowledge_graph.ops.entity_discovery import (
    NAMED_ENTITIES_DISABLED_MSG,
)
from app.agents.actions.knowledge_graph.ops.entity_filters import ENTITY_INDEX_CACHE_KEY
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityAccessError,
)
from app.modules.retrieval.record_query.model import (
    AnyOf,
    FieldCondition,
    Group,
    MentionCondition,
    PersonCondition,
    RecordQueryResult,
)
from tests.support.settle import settle

CONTEXT = EntityAccessContext(
    org_id="org", user_key="ukey", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({"jira"}),
    record_group_ids=frozenset(), app_names={"jira": "Jira"},
)
PRIYA = {"id": "u-p", "fullName": "Priya Nair", "email": "priya@x.io"}
PRIYA_GUEST = {"id": "p-p", "fullName": "Priya Nair", "email": "PRIYA@x.io"}
NAMESAKE = {"id": "u-n", "fullName": "Priya Nair", "email": "pnair@y.io"}


def _state(users: list[dict] = (), *, named: bool = True, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    graph = MagicMock()
    graph.find_users = AsyncMock(return_value=list(users))
    graph.find_people = AsyncMock(return_value=[])
    graph.find_named_nodes = AsyncMock(return_value=[])
    graph.get_person_nodes = AsyncMock(return_value=[])
    policy = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, named_entities=named, record_query=True)
    return {"graph_provider": graph, "org_id": "org", "user_email": "me@x.io",
            KNOWLEDGE_GRAPH_POLICY_STATE_KEY: policy, **extra}


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    run = AsyncMock(return_value=RecordQueryResult(total=3))
    monkeypatch.setattr(op, "run_record_query", run)
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=CONTEXT))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    monkeypatch.setattr(op, "remember_record_ids", MagicMock())
    monkeypatch.setattr(op, "note_retrieved_by", MagicMock())
    return run


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """User id -> the readable record keys the visibility probe finds for that person."""
    pages: dict[str, list[str]] = {}

    async def offsets(graph: object, context: object, people: list[list[tuple[str, str]]], **_: Any) -> list[int | None]:  # noqa: ANN401
        return [0 if pages.get(nodes[0][1]) else None for nodes in people]

    monkeypatch.setattr(people_op, "readable_person_offsets", AsyncMock(side_effect=offsets))
    return pages


def _ran(engine: AsyncMock) -> Any:  # noqa: ANN401
    return engine.await_args.args[2]


async def test_a_name_naming_one_person_runs_with_every_node_of_their_email(
    engine: AsyncMock, readable: dict[str, list[str]],
) -> None:
    readable["u-p"] = ["r1"]
    ok, text = await op.execute_find_records(
        _state([PRIYA, PRIYA_GUEST]), where=[{"person": {"role": "assignee", "name": "priya nair"}}],
    )
    assert ok
    (cond,) = _ran(engine).where
    assert isinstance(cond, PersonCondition) and cond.person.ids == ["u-p", "p-p"]
    assert 'Person "priya nair" is Priya Nair (priya@x.io).' in text
    people_op.readable_person_offsets.assert_awaited()
    assert people_op.readable_person_offsets.await_args.kwargs["edge_types"] == ["ASSIGNED_TO"]


async def test_a_name_that_fits_several_people_counts_them_all_and_tells_each_apart(
    engine: AsyncMock, readable: dict[str, list[str]],
) -> None:
    readable["u-p"], readable["u-n"] = ["r1"], ["r2"]
    each = {"u-p": 2, "u-n": 1}
    engine.side_effect = lambda _graph, _context, query, **_: RecordQueryResult(
        total=sum(each[i] for i in query.where[0].person.ids))
    ok, text = await op.execute_find_records(_state([PRIYA, NAMESAKE]), where=[{"person": {"name": "Priya Nair"}}])
    assert ok and text.startswith("Total: 3 matching records you can open (exact)")
    assert ('The name "Priya Nair" fits several people and the total counts all of them: Priya Nair (pnair@y.io) 1; '
            "Priya Nair (priya@x.io) 2.") in text  # by name, then id, whatever order they were found in
    asked = [c.args[2] for c in engine.await_args_list]
    assert [q.where[0].person.ids for q in asked] == [["u-n", "u-p"], ["u-n"], ["u-p"]]
    assert [q.limit for q in asked[1:]] == [0, 0]


async def test_a_name_that_fits_more_people_than_are_counted_lists_them_and_never_guesses(
    engine: AsyncMock, readable: dict[str, list[str]],
) -> None:
    many = [{"id": f"u-{i}", "fullName": "Priya Nair", "email": f"priya{i}@x.io"} for i in range(6)]
    readable.update({u["id"]: ["r1"] for u in many})
    state = _state(many)
    ok, text = await op.execute_find_records(state, where=[{"person": {"name": "Priya Nair"}}])
    assert sources_read_of_state(state) == {"recordIds": [], "complete": False}
    assert ok and "Several people match" in text
    assert "priya0@x.io" in text and "priya5@x.io" in text and "find_records again" in text
    engine.assert_not_awaited()


async def test_a_namesake_with_nothing_readable_is_never_named(
    engine: AsyncMock, readable: dict[str, list[str]],
) -> None:
    readable["u-p"] = ["r1"]
    _, text = await op.execute_find_records(_state([PRIYA, NAMESAKE]), where=[{"person": {"name": "Priya Nair"}}])
    assert "pnair@y.io" not in text
    assert _ran(engine).where[0].person.ids == ["u-p"]


NOBODY = {"person": {"role": "assignee", "name": "Nobody Here"}}


@pytest.mark.parametrize("where", [
    [NOBODY],
    [{"all_of": [{"field": "priority", "in": ["HIGHEST"]}, NOBODY]}],
    # Run, these would count the records of the person who was meant, or drop them, without a word.
    [{"any_of": [NOBODY, {"field": "priority", "in": ["HIGHEST"]}]}],
    [{"not": NOBODY}],
], ids=["alone", "beside another", "any_of", "not"])
async def test_a_name_no_one_has_is_never_counted_wherever_it_stands(
    engine: AsyncMock, readable: dict[str, list[str]], where: list[dict[str, Any]],
) -> None:
    engine.return_value = RecordQueryResult(total=9, groups=[Group(key="a", label="Ann Lee (ann@x.io)", count=7)], other_groups=2)
    source = {"field": "source", "in": ["JIRA"]}
    ok, text = await op.execute_find_records(_state([]), where=[source, *where])
    lines = text.splitlines()
    assert ok and lines[0] == ('I do not know a person "Nobody Here" as assignee on the records you can open, so nothing was '
                               "counted.")
    assert "Known assignees here, with their number of records: Ann Lee (ann@x.io) 7" in text and "Total:" not in text
    assert "No readable records are linked to a person matching" in lines[-1]  # and where to look for the name instead
    # The one query that ran asks who holds the role, among the sources and types asked about.
    (asked,) = [c.args[2] for c in engine.await_args_list]
    assert asked.limit == 0 and asked.group_by.person_role == "assignee"
    assert [c.model_dump(by_alias=True, exclude_none=True) for c in asked.where] == [source]


async def test_the_reply_for_an_unknown_name_stands_when_the_known_ones_cannot_be_read(
    engine: AsyncMock, readable: dict[str, list[str]],
) -> None:
    engine.side_effect = EntityAccessError("Record query failed")
    ok, text = await op.execute_find_records(_state([]), where=[NOBODY])
    assert ok and text.startswith('I do not know a person "Nobody Here" as assignee') and "Known" not in text


async def test_me_is_the_user_asking(engine: AsyncMock, readable: dict[str, list[str]]) -> None:
    await op.execute_find_records(_state(), where=[{"person": {"name": "me"}}])
    assert _ran(engine).where[0].person.ids == ["me"]


async def test_mentions_need_named_entities(engine: AsyncMock) -> None:
    ok, text = await op.execute_find_records(_state(named=False), where=[{"mentions": {"name": "Acme"}}])
    assert (ok, text) == (False, NAMED_ENTITIES_DISABLED_MSG)
    engine.assert_not_awaited()


async def test_a_mention_is_reported_as_a_text_mention_never_a_field(engine: AsyncMock) -> None:
    ok, text = await op.execute_find_records(_state(), where=[{"mentions": {"name": "Acme"}}])
    assert ok and op.MENTIONS_NOTE in text and "never total or group" in text


# ------------------------------------------------------------- merged names


async def test_find_records_by_person_runs_as_find_records_and_says_it_was_merged(
    engine: AsyncMock, readable: dict[str, list[str]],
) -> None:
    readable["u-p"] = ["r1"]
    ok, text = await merged_listings.find_records_for_person(
        _state([PRIYA]), person="Priya Nair", roles=["assignee", "involved"], record_types=["ticket"], limit=5,
    )
    assert ok and text.startswith("knowledgegraph__find_records_by_person was merged into knowledgegraph__find_records")
    query = _ran(engine)
    any_of, types = query.where
    assert isinstance(any_of, AnyOf) and [c.person.role for c in any_of.any_of] == ["assignee", "involved"]
    assert all(c.person.ids == ["u-p"] for c in any_of.any_of)
    assert isinstance(types, FieldCondition) and types.in_ == ["TICKET"] and query.limit == 5


async def test_a_name_in_several_roles_is_found_by_a_readable_record_in_any_of_them(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Priya is the assignee of a readable ticket and involved in none: the old
    roles=["assignee", "involved"] call listed the ticket, so the merged one must too."""
    probes: list[list[str]] = []

    async def offsets(graph: object, context: object, people: list, *, edge_types: list[str], **_: Any) -> list:  # noqa: ANN401
        probes.append(list(edge_types))
        return [0 if "ASSIGNED_TO" in edge_types else None for _ in people]

    monkeypatch.setattr(people_op, "readable_person_offsets", AsyncMock(side_effect=offsets))
    ok, text = await merged_listings.find_records_for_person(
        _state([PRIYA]), person="Priya Nair", roles=["assignee", "involved"],
    )
    assert ok and "No readable records" not in text
    (any_of,) = _ran(engine).where
    assert [c.person.ids for c in any_of.any_of] == [["u-p"], ["u-p"]]
    assert probes == [["ASSIGNED_TO", "INVOLVED_IN"]]


async def test_find_records_by_entity_routes_each_entity_type_to_its_condition(engine: AsyncMock) -> None:
    state = _state(**{ENTITY_INDEX_CACHE_KEY: {"t1": {"type": "topic", "name": "Payments"}}})
    await merged_listings.find_records_for_entity(state, entity_id="t1")
    assert _ran(engine).where[0].entity.model_dump() == {"type": "topic", "id": "t1"}
    await merged_listings.find_records_for_entity(state, entity_id="o1", entity_type="organization")
    assert _ran(engine).where[0].organization.ids == ["o1"]
    await merged_listings.find_records_for_entity(state, entity_id="u1", entity_type="person")
    assert _ran(engine).where[0].person.ids == ["u1"]


async def test_an_old_cursor_cannot_continue_and_says_what_to_call(engine: AsyncMock) -> None:
    ok, text = await merged_listings.find_records_for_entity(
        _state(), entity_id="g1", entity_type="record_group", cursor="20",
    )
    assert ok is False and 'knowledgegraph__find_records(where=[{"entity"' in text
    engine.assert_not_awaited()


async def test_find_records_by_value_keeps_date_to_inclusive_and_its_sources(engine: AsyncMock) -> None:
    mar_1, mar_31, apr_1 = 1_772_323_200_000, 1_774_915_200_000, 1_775_001_600_000
    ok, _ = await merged_listings.find_records_for_value(
        _state(), kinds=["date"], date_from=mar_1, date_to=mar_31, amount_min=0, amount_max=0,
        source_ids=["jira"],
    )
    assert ok
    mention, = _ran(engine).where
    assert isinstance(mention, MentionCondition) and mention.mentions.amount is None
    assert mention.entity_filter()["mentionedDate"] == {"from": mar_1, "to": apr_1}
    assert engine.await_args.kwargs["apps"] == ["jira"]


@pytest.mark.parametrize(("ends", "amount"), [
    ({"amount_min": 0, "amount_max": 100}, {"from": 0, "to": 100}),
    ({"amount_min": -500, "amount_max": 0}, {"from": -500, "to": 0}),
    ({"amount_min": 50, "amount_max": 0}, {"from": 50}),
    ({"amount_min": 0, "amount_max": 0, "currency": "USD"}, {"currency": "USD"}),
])
async def test_find_records_by_value_keeps_a_zero_end_that_bounds_the_range(
    engine: AsyncMock, ends: dict[str, Any], amount: dict[str, Any],
) -> None:
    await merged_listings.find_records_for_value(_state(), **ends)
    (mention,) = _ran(engine).where
    assert mention.mentions.amount.model_dump(by_alias=True, exclude_none=True) == amount


async def test_find_records_by_value_with_entity_ids_is_answered_by_the_old_tool(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = AsyncMock(return_value=(True, "Records mentioning Acme: 2"))
    monkeypatch.setattr(merged_listings, "execute_find_records_by_value", old)
    ok, text = await merged_listings.find_records_for_value(
        _state(), entity_ids=["e-acme"], amount_min=0, amount_max=100, cursor="20",
    )
    assert ok and text.endswith("Records mentioning Acme: 2") and "takes no entity_ids" in text
    kwargs = old.await_args.kwargs
    assert kwargs["entity_ids"] == ["e-acme"] and kwargs["cursor"] == "20" and kwargs["amount_min"] == 0
    engine.assert_not_awaited()


async def test_the_call_to_use_instead_says_it_does_not_keep_the_source_restriction(engine: AsyncMock) -> None:
    ok, text = await merged_listings.find_records_for_value(_state(), name="Acme", source_ids=["jira"])
    assert ok and 'limited to source_ids ["jira"]' in text.splitlines()[0]
    ok, text = await merged_listings.find_records_for_value(_state(), name="Acme", source_ids=["jira"], cursor="20")
    assert not ok and 'limited to source_ids ["jira"]' in text


async def test_find_records_by_value_with_a_knowledge_base_reads_it_as_a_container(engine: AsyncMock) -> None:
    await merged_listings.find_records_for_value(_state(), name="Acme", source_ids=["kb-1"])
    mention, container = _ran(engine).where
    assert container.field == "container" and container.in_ == ["kb-1"]
    assert engine.await_args.kwargs["apps"] is None


# ------------------------------------------------------------- recall check


def _possible(key: str) -> dict[str, Any]:
    return {"_key": key, "recordName": f"Ticket {key}", "recordType": "TICKET", "connectorName": "JIRA",
            "people": [], "organizations": [], "links": []}


async def test_possible_matches_are_listed_apart_cited_and_never_in_the_total(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval.record_query.recall import RecallCheck

    check = RecallCheck(ran=True, possible=[_possible(f"p{i}") for i in range(12)])
    monkeypatch.setattr(op, "start_search", MagicMock(return_value=None))  # no search left running unread
    monkeypatch.setattr(op, "finish_recall", AsyncMock(return_value=check))
    op.cite_listed_records.return_value = {"p0": "[R1]"}
    ok, text = await op.execute_find_records(_state(), where=[{"field": "status", "in": ["OPEN"]}])
    lines = text.splitlines()
    assert ok and lines[0] == "Total: 3 matching records you can open (exact)"
    (header,) = [line for line in lines if line.startswith("Possible matches the graph could not confirm: 12")]
    assert op.POSSIBLE_RULE in header
    listed = [line for line in lines[lines.index(header) + 1:] if line.startswith("- ")]
    assert len(listed) == 10 and '"cite":"[R1]"' in listed[0]
    cited = op.cite_listed_records.await_args.args[3]
    assert {"p0", "p9"} <= set(cited) and "p10" not in cited


@pytest.mark.parametrize(("check", "line"), [
    ({"failed": True}, op.RECALL_DID_NOT_RUN),
    ({"skipped": "no_terms"}, op.RECALL_SKIPPED),
])
async def test_a_recall_check_that_did_not_run_says_so(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch, check: dict[str, Any], line: str,
) -> None:
    from app.modules.retrieval.record_query.recall import RecallCheck

    monkeypatch.setattr(op, "start_search", MagicMock(return_value=None))  # no search left running unread
    monkeypatch.setattr(op, "finish_recall", AsyncMock(return_value=RecallCheck(**check)))
    ok, text = await op.execute_find_records(_state(), where=[{"field": "status", "in": ["OPEN"]}])
    assert ok and line in text.splitlines()


async def test_a_pure_describe_runs_no_recall_check(engine: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    finish = AsyncMock()
    monkeypatch.setattr(op, "finish_recall", finish)
    start = MagicMock()
    monkeypatch.setattr(op, "start_search", start)
    ok, text = await op.execute_find_records(_state(), describe=["status"], limit=0)
    assert ok and "Recall check" not in text
    finish.assert_not_awaited()
    start.assert_not_called()


async def test_the_recall_search_is_the_search_tools_call_within_the_turns_scope(engine: AsyncMock) -> None:
    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(return_value={
        "searchResults": [{"metadata": {"recordId": "r2"}}, {"metadata": {"recordId": "r1"}}],
        "virtual_to_record_map": {"v1": {"_key": "r1"}, "v3": {"_key": "r3"}},
    })
    state = _state(retrieval_service=retrieval, user_id="user-1",
                   filters={"apps": ["jira"], "strictScope": True}, is_placeholder_agent=False)
    search = op._search(state, CONTEXT)
    assert await search("ravi open", {"source_created_after_ms": 1}) == ["r2", "r1", "r3"]
    kwargs = retrieval.search_with_filters.await_args.kwargs
    assert kwargs["queries"] == ["ravi open"] and kwargs["limit"] == op.RECALL_TOP_K
    assert kwargs["filter_groups"]["apps"] == ["jira"] and kwargs["filter_groups"]["strictScope"] is True
    assert kwargs["time_range"] == {"source_created_after_ms": 1} and kwargs["user_id"] == "user-1"
    # The org the access check resolved, never one read off the state.
    assert kwargs["org_id"] == CONTEXT.org_id


async def test_a_search_that_answers_with_an_error_status_is_a_failed_check(engine: AsyncMock) -> None:
    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(return_value={"status_code": 503, "message": "down"})
    with pytest.raises(RuntimeError):
        await op._search(_state(retrieval_service=retrieval), CONTEXT)("x", None)


async def test_a_cursor_page_runs_no_new_search_and_says_the_check_ran_on_the_first_page(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval.record_query.paging import encode_cursor

    start = MagicMock(return_value=None)
    finish = AsyncMock()
    monkeypatch.setattr(op, "start_search", start)
    monkeypatch.setattr(op, "finish_recall", finish)
    ok, text = await op.execute_find_records(
        _state(), where=[{"field": "status", "in": ["OPEN"]}], cursor=encode_cursor("newest", (-5, "r9")),
    )
    assert ok and op.RECALL_ON_FIRST_PAGE in text.splitlines()
    start.assert_not_called()
    finish.assert_not_awaited()


# ------------------------------------------------------------- the judge


class _JudgeModel:
    def __init__(self, reply: str = '{"verdicts": []}', *, delay: float = 0.0) -> None:
        self.reply, self.delay, self.prompts = reply, delay, []

    async def ainvoke(self, messages: list[Any], config: Any = None) -> Any:  # noqa: ANN401
        import asyncio

        from langchain_core.messages import AIMessage

        self.prompts.append(messages[1].content)
        if self.delay:
            await asyncio.sleep(self.delay)
        return AIMessage(content=self.reply)


def _judged_run(monkeypatch: pytest.MonkeyPatch, possible: list[dict[str, Any]], passages: dict[str, list[str]]) -> None:
    """The recall check returns ``possible``; its search saw ``passages``."""
    from app.modules.retrieval.record_query.recall import RecallCheck

    def search(state: Any, context: Any, sink: dict[str, list[str]] | None = None) -> Any:  # noqa: ANN401
        if sink is not None:
            sink.update(passages)
        return None

    monkeypatch.setattr(op, "_search", search)
    monkeypatch.setattr(op, "start_search", MagicMock(return_value=None))
    monkeypatch.setattr(op, "finish_recall", AsyncMock(return_value=RecallCheck(ran=True, possible=possible)))


@pytest.mark.parametrize(("spelled", "searched"), [
    ("Harbor Plan", ["Harbor Plan"]),    # a record they can open still spells it so
    ("harbor", ["harbor"]),              # only another spelling is on records they can open
    (None, []),                          # they can open none that links it
    ("fails", []),
    ("is late", []),
])
async def test_a_remembered_entity_name_is_used_only_as_a_record_the_user_can_open_now_spells_it(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch, spelled: str | None, searched: list[str],
) -> None:
    from app.agents.actions.knowledge_graph.ops import entity_records
    from app.modules.retrieval.entity_permissions import EntityRecordPage
    from app.modules.retrieval.record_query.recall import RecallCheck

    asked: list[str] = []

    async def search(text: str, time_range: Any) -> list[str]:  # noqa: ANN401
        asked.append(text)
        return []

    async def finish(graph: Any, context: Any, result: Any, task: Any, **_: Any) -> RecallCheck:  # noqa: ANN401
        await task
        return RecallCheck(ran=True, possible=[_possible("p0")])

    model = _JudgeModel()
    monkeypatch.setattr(op, "_judge_model", AsyncMock(return_value=(model, "query")))
    monkeypatch.setattr(op, "_search", lambda *_: search)
    monkeypatch.setattr(op, "finish_recall", finish)
    page = EntityRecordPage(records=[{"_key": "r1"}] if spelled else [], next_offset=None)

    async def list_records(*_: Any, **__: Any) -> EntityRecordPage:  # noqa: ANN401
        if spelled == "fails":
            raise RuntimeError("down")
        if spelled == "is late":
            await asyncio.Event().wait()
        return page

    if spelled == "is late":
        monkeypatch.setattr(op, "NAME_LOOKUP_MIN_SECONDS", 0.05)
    listing = AsyncMock(side_effect=list_records)
    monkeypatch.setattr(entity_records, "list_accessible_entity_records", listing)
    state = _state(**{ENTITY_INDEX_CACHE_KEY: {
        "t1": {"type": "topic", "name": "Harbor Plan"}, "t2": {"type": "topic", "name": "Not asked for"},
    }})
    state["graph_provider"].get_record_taxonomy_links = AsyncMock(return_value=[{
        "recordId": "r1", "entityId": "t1", "collection": "topics", "name": "the stored name",
        "extractedName": spelled, "extractedNames": [spelled], "canonical": True,
    }])
    ok, _ = await op.execute_find_records(state, where=[{"entity": {"type": "topic", "id": "t1"}}])
    assert ok and asked == searched
    (prompt,) = model.prompts
    assert [n for n in ("Harbor Plan", "harbor", "Not asked for") if f"is {n}" in prompt] == searched
    assert [(c.kwargs["entity_id"], c.kwargs["offset"]) for c in listing.await_args_list] == [("t1", 0)]


async def test_a_query_that_fails_ends_the_name_lookup_beside_it(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.agents.actions.knowledge_graph.ops import entity_records

    started, ended = asyncio.Event(), asyncio.Event()

    async def listing(*_: Any, **__: Any) -> None:  # noqa: ANN401
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    async def fails(*_: Any, **__: Any) -> None:  # noqa: ANN401
        await started.wait()
        raise op.EntityAccessError("down")

    monkeypatch.setattr(entity_records, "list_accessible_entity_records", listing)
    monkeypatch.setattr(op, "NAME_LOOKUP_MIN_SECONDS", 60.0)
    engine.side_effect = fails
    state = _state(**{ENTITY_INDEX_CACHE_KEY: {"t1": {"type": "topic", "name": "Harbor Plan"}}})
    ok, text = await settle(op.execute_find_records(state, where=[{"entity": {"type": "topic", "id": "t1"}}]))
    assert (ok, text) == (False, op.LOOKUP_FAILED_MSG)
    await settle(ended.wait())


async def test_no_possible_matches_no_judge_call(engine: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    _judged_run(monkeypatch, [], {})
    model = _JudgeModel()
    ok, text = await op.execute_find_records(_state(llm=model), where=[{"field": "status", "in": ["OPEN"]}])
    assert ok and model.prompts == [] and "Judge" not in text and "model judgement" not in text


async def test_judged_matches_list_supports_first_drop_contradicted_and_leave_the_total(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _judged_run(monkeypatch, [_possible("p0"), _possible("p1"), _possible("p2")], {
        "p0": ["p0 is still waiting on the vendor."],
        "p1": ["Closed by Ann last week."],
        "p2": ["Ravi picked this up and owns it now."],
    })
    model = _JudgeModel(json.dumps({"verdicts": [
        {"id": "c1", "verdict": "unclear", "quote": ""},
        {"id": "c2", "verdict": "contradicts", "quote": "Closed by Ann"},
        {"id": "c3", "verdict": "supports", "quote": "Ravi picked this up"},
    ]}))
    ok, text = await op.execute_find_records(_state(llm=model), where=[{"field": "status", "in": ["OPEN"]}])
    lines = text.splitlines()
    assert ok and len(model.prompts) == 1
    assert lines[0] == "Total: 3 matching records you can open (exact)"
    assert op.JUDGED_NOTE in lines and op.UNCLEAR_HINT in lines
    (header,) = [line for line in lines if line.startswith("Possible matches the graph could not confirm:")]
    assert header.startswith("Possible matches the graph could not confirm: 2 (1 likely by model judgement, "
                             "1 unclear; 1 contradicted by their own text and dropped).")
    likely = lines.index(op.LIKELY_HEADER.format(n=1))
    still = lines.index(op.STILL_POSSIBLE_HEADER.format(n=1))
    assert likely < still
    assert '"record_id":"p2"' in lines[likely + 1] and '"judge_quote":"Ravi picked this up"' in lines[likely + 1]
    assert '"record_id":"p0"' in lines[still + 1] and '"p1"' not in text
    assert "p1" not in op.cite_listed_records.await_args.args[3]


async def test_a_late_judge_shows_the_possible_matches_unjudged_and_says_so(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval.record_query import judge

    monkeypatch.setattr(judge, "JUDGE_DEADLINE_SECONDS", 0.05)
    _judged_run(monkeypatch, [_possible("p0"), _possible("p1")], {"p0": ["text"]})
    ok, text = await op.execute_find_records(_state(llm=_JudgeModel(delay=1.0)),
                                             where=[{"field": "status", "in": ["OPEN"]}])
    lines = text.splitlines()
    assert ok and lines[0] == "Total: 3 matching records you can open (exact)"
    assert op.JUDGE_DID_NOT_RUN.format(why="timed out") in lines
    assert sum(1 for line in lines if line.startswith('- {"title":"Ticket p')) == 2


async def test_only_admitted_candidates_and_their_own_passages_are_sent(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _judged_run(monkeypatch, [_possible("p0"), {**_possible("p1"), "virtualRecordId": "v-1"}], {
        "p0": ["p0 own text"], "vid:v-1": ["p1 shared copy text"], "secret": ["text of a record never admitted"],
    })
    model = _JudgeModel()
    await op.execute_find_records(_state(llm=model), where=[{"field": "status", "in": ["OPEN"]}])
    (prompt,) = model.prompts
    assert "p0 own text" in prompt and "p1 shared copy text" in prompt
    assert "never admitted" not in prompt and "Candidate c3" not in prompt


async def test_the_judge_can_be_switched_off(engine: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.retrieval.record_query import judge

    monkeypatch.setattr(judge, "JUDGE_ENABLED", False)
    _judged_run(monkeypatch, [_possible("p0")], {"p0": ["text"]})
    model = _JudgeModel()
    ok, text = await op.execute_find_records(_state(llm=model), where=[{"field": "status", "in": ["OPEN"]}])
    assert ok and model.prompts == [] and "Judge" not in text and '"record_id":"p0"' in text


async def test_the_recall_search_keeps_each_hits_passages_for_the_judge(engine: AsyncMock) -> None:
    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(return_value={"searchResults": [
        {"metadata": {"recordId": "r1", "virtualRecordId": "v1"}, "content": "first"},
        {"metadata": {"recordId": "r1", "virtualRecordId": "v1"}, "content": "second"},
        {"metadata": {"recordId": "r2"}, "content": ["not text"]},
    ]})
    passages: dict[str, list[str]] = {}
    await op._search(_state(retrieval_service=retrieval), CONTEXT, passages)("x", None)
    assert passages == {"r1": ["first", "second"], "vid:v1": ["first", "second"]}


async def test_a_judge_that_breaks_before_its_call_never_fails_the_tool(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.retrieval.record_query import judge

    _judged_run(monkeypatch, [_possible("p0")], {"p0": ["text"]})
    monkeypatch.setattr(judge, "bounded_passages", MagicMock(side_effect=ValueError("bad passage")))
    ok, text = await op.execute_find_records(_state(llm=_JudgeModel()), where=[{"field": "status", "in": ["OPEN"]}])
    assert ok and op.JUDGE_DID_NOT_RUN.format(why="error") in text.splitlines() and '"record_id":"p0"' in text


async def test_a_judgement_with_only_likely_matches_has_no_fetch_hint(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _judged_run(monkeypatch, [_possible("p0")], {"p0": ["Ravi owns it."]})
    model = _JudgeModel(json.dumps({"verdicts": [{"id": "c1", "verdict": "supports", "quote": "Ravi owns it"}]}))
    ok, text = await op.execute_find_records(_state(llm=model), where=[{"field": "status", "in": ["OPEN"]}])
    assert ok and op.UNCLEAR_HINT not in text
    assert "Possible matches the graph could not confirm: 1 (1 likely by model judgement, 0 unclear)." in text


async def test_the_judge_uses_the_low_effort_query_role_model_and_logs_the_role(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    import app.utils.llm as llm_module

    role_model, chat_model = _JudgeModel(), _JudgeModel()
    lookup = AsyncMock(return_value=(role_model, {"configuration": {"model": "small"}}))
    monkeypatch.setattr(llm_module, "get_llm_for_role", lookup)
    _judged_run(monkeypatch, [_possible("p0")], {"p0": ["text"]})
    with caplog.at_level(logging.INFO, logger=op.logger.name):
        await op.execute_find_records(_state(llm=chat_model, config_service=MagicMock()),
                                      where=[{"field": "status", "in": ["OPEN"]}])
    assert len(role_model.prompts) == 1 and chat_model.prompts == []
    assert lookup.await_args.args[1] == "query" and lookup.await_args.kwargs["reasoning_effort"] == "low"
    assert any("judge: model role=query" in r.getMessage() for r in caplog.records)


async def test_the_judge_falls_back_to_the_chat_model_when_no_query_model_can_be_built(
    engine: AsyncMock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    import app.utils.llm as llm_module

    chat_model = _JudgeModel()
    monkeypatch.setattr(llm_module, "get_llm_for_role", AsyncMock(side_effect=ValueError("no models")))
    _judged_run(monkeypatch, [_possible("p0")], {"p0": ["text"]})
    with caplog.at_level(logging.INFO, logger=op.logger.name):
        await op.execute_find_records(_state(llm=chat_model, config_service=MagicMock()),
                                      where=[{"field": "status", "in": ["OPEN"]}])
    assert len(chat_model.prompts) == 1
    assert any("judge: model role=chat" in r.getMessage() for r in caplog.records)
