"""``find_records`` with ``text``: the filter decides the matches and the exact total; the text ranks them and counts each phrase,
each line with a fixed label that never makes a ranking or a text test read as an exact count. A word with no field is sent back
as text; text alone ranks without counting."""

from __future__ import annotations

import asyncio
import functools
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.agent_loop.knowledge_graph_policy import KnowledgeGraphMode
from app.modules.agents.privacy.ledger import UNNAMED_STATE_KEY
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.record_query.model import (
    TEXT_NESTED_MSG,
    PhraseCount,
    RecordQueryResult,
)
from app.modules.retrieval.record_query.paging import NEWEST, encode_cursor
from app.modules.retrieval.record_query.policy import (
    CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND,
    SOURCES_LEFT_OUT,
    SOURCES_LEFT_OUT_NO_BOUND,
    WORDS_ONLY_RANKING,
)
from app.modules.retrieval.record_query.text_step import (
    TEXT_EMBED_WAIT_SECONDS,
    Hits,
    Match,
    RankedWithin,
    TextOutcome,
    TextStep,
)
from app.modules.retrieval.record_query.text_step import (
    run_text_step as real_run_text_step,
)
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state

ROWS = [
    {"_key": "r1", "virtualRecordId": "v1", "recordName": "Checkout slow on mobile", "recordType": "TICKET", "indexingStatus": "COMPLETED"},
    {"_key": "r2", "virtualRecordId": "v2", "recordName": "Login page typo", "recordType": "TICKET", "indexingStatus": "COMPLETED"},
    {"_key": "r3", "virtualRecordId": None, "recordName": "Pending upload", "recordType": "FILE", "indexingStatus": "QUEUED"},
]
WHERE = [{"field": "record_type", "in": ["TICKET"]}]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"outcome": TextOutcome(ranked=["r1"], ranked_within=RankedWithin.FILTER)}
    engine = AsyncMock(return_value=RecordQueryResult(total=3, matched_rows=list(ROWS), matched_ids=frozenset({"r1", "r2", "r3"}),
                                                      text_pending=1, no_searchable_text=1))
    monkeypatch.setattr(op, "run_record_query", engine)
    monkeypatch.setattr(op, "load_entity_access_context",
                        AsyncMock(return_value=MagicMock(org_id="org", row_scopes=(), app_names={}, leaves_out=False)))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    monkeypatch.setattr(op, "remember_record_ids", MagicMock())
    monkeypatch.setattr(op, "note_retrieved_by", MagicMock())
    monkeypatch.setattr(op, "_attribute_lines", AsyncMock(return_value=[]))

    async def step(text: Any, matches: Any, searcher: Any, **kw: Any) -> TextOutcome:  # noqa: ANN401
        seen.update(text=text, matches=matches, kw=kw)
        return seen["outcome"]

    monkeypatch.setattr(op, "run_text_step", step)
    seen["engine"] = engine
    return seen


def _state_with_search() -> dict[str, Any]:
    state = _state()
    retrieval = MagicMock()
    retrieval.vector_db_service.exact_search_max_points = MagicMock(return_value=40_000)
    state["retrieval_service"] = retrieval
    return state


async def test_the_exact_total_leads_and_the_ranking_is_labelled_an_order(world: dict[str, Any]) -> None:
    world["outcome"] = TextOutcome(ranked=["r1"], ranked_within=RankedWithin.FILTER, no_searchable_text=1,
                                   contains=[PhraseCount(phrase="ERR_502", count=1, complete=True)])
    ok, text = await op.execute_find_records(_state_with_search(), where=WHERE,
                                             text={"about": "checkout latency", "phrases": ["ERR_502"]})
    lines = text.splitlines()
    assert ok and lines[0] == "Total: 3 matching records you can open (exact)"
    ranked = lines.index(op.RANKED_IN_FILTER.format(about="checkout latency"))
    assert '"record_id":"r1"' in lines[ranked + 1] and "Checkout slow" in lines[ranked + 1]
    assert ('Contains "ERR_502" (contains: a text test over the records\' own text, not a filter): 1 among the 2 matches '
            "searchable by text") in text
    assert op.TEXT_CHECKED_ON.format(s=2, m=3, n=1, why="1 still indexing, 0 not being indexed") in text and op.OWN_TEXT_NOTE in text
    assert world["matches"] == [Match("r1", "v1", True), Match("r2", "v2", True), Match("r3", None, False)]


async def test_a_phrase_count_that_could_not_finish_is_at_least_and_says_why(world: dict[str, Any]) -> None:
    world["outcome"] = TextOutcome(contains=[PhraseCount(phrase="refund", count=4, complete=False, reason="lookups_spent")])
    _, text = await op.execute_find_records(_state_with_search(), where=WHERE, text={"phrases": ["refund"]})
    assert ": at least 4 among the 2 matches searchable by text; too many records hold its words to check them all" in text


@pytest.mark.parametrize(("count", "lines", "said"), [
    (1, [SOURCES_LEFT_OUT], "at least 1"),
    (0, [SOURCES_LEFT_OUT], "not counted"),
    (1, [CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND, SOURCES_LEFT_OUT_NO_BOUND], "1"),  # the matches may be too many, so those that hold the phrase may be too
])
async def test_a_phrase_count_is_no_final_number_beside_a_source_left_out(
    world: dict[str, Any], count: int, lines: list[str], said: str,
) -> None:
    world["engine"].return_value.sources_left_out = True
    world["engine"].return_value.not_exact = lines
    world["outcome"] = TextOutcome(contains=[PhraseCount(phrase="refund", count=count, complete=True)])
    _, text = await op.execute_find_records(_state_with_search(), where=WHERE, text={"phrases": ["refund"]})
    assert f"): {said} among the 2 matches searchable by text; not every source you can open records in was read" in text


@pytest.mark.parametrize(("outcome", "line"), [
    (TextOutcome(TextStep.NARROW_TO_RANK), op.NARROW_TO_RANK.format(about="refunds")),
    (TextOutcome(TextStep.DID_NOT_RUN, reason="timeout"), op.TEXT_DID_NOT_RUN.format(why="timed out")),
    (TextOutcome(ranked=["r2"], ranked_within=RankedWithin.TOP_PASSAGES), op.RANKED_IN_TOP_PASSAGES.format(about="refunds")),
])
async def test_every_text_outcome_has_its_fixed_line(world: dict[str, Any], outcome: TextOutcome, line: str) -> None:
    world["outcome"] = outcome
    _, text = await op.execute_find_records(_state_with_search(), where=WHERE, text={"about": "refunds"})
    assert line in text and text.splitlines()[0].startswith("Total: 3 ")


@pytest.mark.parametrize(("within", "header"), [
    (RankedWithin.FILTER, "WORDS_IN_FILTER"), (RankedWithin.TOP_PASSAGES, "WORDS_IN_TOP_PASSAGES"),
    (RankedWithin.SCOPE, "WORDS_IN_SCOPE"),
])
async def test_a_words_only_ranking_is_labelled_so_and_never_as_one_by_meaning(
    world: dict[str, Any], within: RankedWithin, header: str,
) -> None:
    world["outcome"] = TextOutcome(TextStep.WORDS_ONLY, ranked=["r1"], ranked_within=within)
    _, text = await op.execute_find_records(_state_with_search(), where=WHERE, text={"about": "refunds"})
    lines = text.splitlines()
    label = lines.index(WORDS_ONLY_RANKING)
    assert lines[label + 1] == getattr(op, header).format(about="refunds") and "Checkout slow" in lines[label + 2]
    assert "relevan" not in lines[label + 1]
    assert lines[0].startswith("Total: 3 ") and op.TEXT_DID_NOT_RUN.split("(")[0] not in text
    world["outcome"] = TextOutcome(ranked=["r1"], ranked_within=RankedWithin.FILTER)
    _, text = await op.execute_find_records(_state_with_search(), where=WHERE, text={"about": "refunds"})
    assert WORDS_ONLY_RANKING not in text


async def test_the_filter_answer_never_waits_for_the_text_step(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine's total is decided before the text step starts, and a text search that never answers ends at the step's
    deadline with the total standing."""
    events: list[str] = []
    engine = world["engine"]

    async def counted(*a: Any, **k: Any) -> RecordQueryResult:  # noqa: ANN401
        events.append("engine")
        return engine.return_value

    monkeypatch.setattr(op, "run_record_query", counted)

    class Hanging:
        def exact_cap(self) -> int:
            return 40_000

        async def count_points(self, vrids: list[str]) -> int:
            events.append("text")
            return 1

        async def hybrid(self, *a: Any, **k: Any) -> Hits:  # noqa: ANN401
            await asyncio.Event().wait()
            raise AssertionError

    monkeypatch.setattr(op, "_TextSearcher", lambda state, org_id: Hanging())
    monkeypatch.setattr(op, "run_text_step", functools.partial(real_run_text_step, deadline_seconds=0.05))
    ok, text = await asyncio.wait_for(
        op.execute_find_records(_state_with_search(), where=WHERE, text={"about": "refunds"}), timeout=5)
    assert ok and events == ["engine", "text"]
    assert text.splitlines()[0] == "Total: 3 matching records you can open (exact)"
    assert op.TEXT_DID_NOT_RUN.format(why="timed out") in text


async def test_the_text_never_changes_the_total_or_the_groups(world: dict[str, Any]) -> None:
    world["outcome"] = TextOutcome(ranked=[], ranked_within=RankedWithin.FILTER,
                                   contains=[PhraseCount(phrase="zzz", count=0, complete=True)])
    _, text = await op.execute_find_records(_state_with_search(), where=WHERE, text={"about": "x", "phrases": ["zzz"]})
    assert "Total: 3 matching records" in text


async def test_a_cursor_page_does_not_rank_again(world: dict[str, Any]) -> None:
    world.pop("matches", None)
    _, text = await op.execute_find_records(_state_with_search(), where=WHERE, text={"about": "x"},
                                          cursor=encode_cursor(NEWEST, (-5, "r1")))
    assert "matches" not in world and op.TEXT_ON_FIRST_PAGE in text


async def test_without_a_retrieval_service_the_ranking_did_not_run(world: dict[str, Any]) -> None:
    _, text = await op.execute_find_records(_state(), where=WHERE, text={"about": "x"})
    assert op.TEXT_DID_NOT_RUN.format(why="the search failed") in text


async def test_text_inside_a_condition_is_refused_with_the_rule(world: dict[str, Any]) -> None:
    ok, text = await op.execute_find_records(_state(), where=[{"any_of": [{"text": {"about": "x"}}]}])
    assert not ok and TEXT_NESTED_MSG in text
    world["engine"].assert_not_called()


async def test_an_unknown_field_is_sent_back_as_text(world: dict[str, Any]) -> None:
    ok, text = await op.execute_find_records(_state(), where=[{"field": "topic", "in": ["refunds"]}])
    assert not ok and text.endswith(op.UNKNOWN_FIELD_HINT)


async def test_text_alone_ranks_in_scope_without_a_count(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    world["outcome"] = TextOutcome(ranked=["r9"], ranked_within=RankedWithin.SCOPE)
    state = _state_with_search()
    state["graph_provider"].get_record_query_rows = AsyncMock(return_value=[{"_key": "r9", "recordName": "Refund policy"}])

    async def admitted(provider: object, context: object, ids: list[str]) -> frozenset[str]:
        return frozenset(ids)

    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    ok, text = await op.execute_find_records(state, text={"about": "refund policy"})
    assert state["graph_provider"].get_record_query_rows.call_args.kwargs["admitted"].ids == ("r9",)
    assert ok and world["matches"] is None
    world["engine"].assert_not_called()
    assert "Total:" not in text and op.RANKED_IN_SCOPE.format(about="refund policy") in text and "Refund policy" in text


@pytest.mark.parametrize("counted", [True, False])
async def test_a_phrase_count_of_text_alone_marks_sources_it_does_not_name(world: dict[str, Any], counted: bool) -> None:
    world["outcome"] = TextOutcome(contains=[PhraseCount(phrase="E-1", count=7, complete=False)] if counted else [])
    state = _state_with_search()
    ok, _ = await op.execute_find_records(state, text={"phrases": ["E-1"]} if counted else {"about": "checkout"})
    assert ok
    assert state.get(UNNAMED_STATE_KEY, False) is counted


async def test_text_alone_cannot_be_counted_grouped_or_totalled(world: dict[str, Any]) -> None:
    ok, text = await op.execute_find_records(_state(), text={"about": "x"}, group_by={"field": "priority"})
    assert not ok and "name a condition" in text


async def test_the_text_parameter_is_offered_and_the_definition_stays_small() -> None:
    from app.agent_loop_lib.core.tokens import count_schema_tokens
    from tests.unit.agents.actions.knowledge_graph.test_find_records_surface import (
        FIND_RECORDS,
        _build,
    )

    _, _, served = _build(record_query=True)
    (tool,) = [t for t in served if t.name == FIND_RECORDS]
    assert "text" in {p.name for p in tool.parameters} and "text.about" in tool.description
    assert count_schema_tokens([tool.to_schema()]) <= 2_000


# ---- the adapter between the text step and the search tool's retrieval calls ----

def _retrieval(answer: dict[str, Any]) -> MagicMock:
    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(return_value=answer)
    retrieval.search_lexical = AsyncMock(return_value="lexical")
    retrieval.count_record_points = AsyncMock(return_value=7)
    return retrieval


def _searcher(answer: dict[str, Any]) -> op._TextSearcher:
    state = _state()
    state["user_id"] = "user-1"
    state["retrieval_service"] = _retrieval(answer)
    return op._TextSearcher(state, "org")


HIT = {"metadata": {"recordId": "r1", "virtualRecordId": "v1"}}


async def test_the_exact_search_is_narrowed_to_the_matches_virtual_records() -> None:
    searcher = _searcher({"status": "success", "searchResults": [HIT]})
    hits = await searcher.hybrid("q", ["v1", "v2"], exact=True, limit=5)
    kwargs = searcher.retrieval.search_with_filters.await_args.kwargs
    assert (kwargs["virtual_record_ids_from_tool"], kwargs["exact"], kwargs["limit"]) == (["v1", "v2"], True, 5)
    assert (hits.pairs, hits.state) == ([("r1", "v1")], "ok")


@pytest.mark.parametrize("flag", ["searchDegraded", "searchIncomplete", "narrowingIncomplete"])
async def test_a_search_that_answered_from_part_of_the_index_is_never_a_ranking(flag: str) -> None:
    searcher = _searcher({"status": "success", "searchResults": [HIT], flag: True})
    hits = await searcher.hybrid("q", ["v1"], exact=True, limit=5)
    assert (hits.pairs, hits.state) == ([], "degraded")


@pytest.mark.parametrize(("refused", "state"), [("too_many", "refused"), ("busy", "busy"), ("unsupported", "failed")])
async def test_an_exact_refusal_keeps_its_reason(refused: str, state: str) -> None:
    searcher = _searcher({"status": "error", "searchResults": [], "exactRefused": refused})
    assert (await searcher.hybrid("q", ["v1"], exact=True, limit=5)).state == state


@pytest.mark.parametrize(("status", "state"), [
    ("empty_response", "ok"), ("accessible_records_not_found", "ok"), ("selection_empty", "ok"),
    ("error", "failed"), ("search_timed_out", "failed"), ("search_index_unavailable", "failed"),
])
async def test_a_search_that_did_not_answer_is_failed_and_an_empty_scope_is_no_hits(status: str, state: str) -> None:
    searcher = _searcher({"status": status, "searchResults": []})
    assert (await searcher.hybrid("q", None, exact=False, limit=5)).state == state


async def test_the_search_gives_the_dense_embed_its_wait_and_a_words_only_answer_is_marked() -> None:
    searcher = _searcher({"status": "success", "searchResults": [HIT], "sparseOnly": True})
    hits = await searcher.hybrid("q", ["v1"], exact=True, limit=5)
    assert searcher.retrieval.search_with_filters.await_args.kwargs["dense_wait_seconds"] == TEXT_EMBED_WAIT_SECONDS
    assert (hits.pairs, hits.state, hits.words_only) == ([("r1", "v1")], "ok", True)
    full = await _searcher({"status": "success", "searchResults": [HIT]}).hybrid("q", ["v1"], exact=True, limit=5)
    assert (full.state, full.words_only) == ("ok", False)


async def test_a_late_meaning_on_a_store_with_no_sparse_leg_is_a_timeout_not_an_empty_ranking() -> None:
    searcher = _searcher({"status": "search_timed_out", "searchResults": [], "denseLate": True})
    hits = await searcher.hybrid("q", None, exact=False, limit=5)
    assert (hits.pairs, hits.state, hits.words_only) == ([], "timeout", False)


async def test_a_phrase_lookup_and_the_point_count_are_narrowed_to_the_matches() -> None:
    searcher = _searcher({"status": "success"})
    assert await searcher.lexical("gateway", ["v1", "v2"]) == "lexical"
    args, kwargs = searcher.retrieval.search_lexical.await_args
    assert args[0] == ["gateway"] and kwargs["virtual_record_ids"] == ["v1", "v2"]
    assert await searcher.count_points(["v1"]) == 7
    assert searcher.retrieval.count_record_points.await_args.args == ("org", "user-1", ["v1"])


async def test_text_alone_never_reports_a_phrase_count_as_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the real text step: with no filter the lookup's fullness counts chunks the user cannot read."""
    from app.modules.retrieval.lexical_search import LexicalHit, LexicalSearchResult

    state = _state()
    retrieval = _retrieval({"status": "success", "searchResults": []})
    retrieval.search_lexical = AsyncMock(return_value=LexicalSearchResult(
        hits=[[LexicalHit("v1", "ERR_502 seen", 1.0)]], capped=[False], empty_query=[False]))
    retrieval.vector_db_service.exact_search_max_points = MagicMock(return_value=40_000)
    state["retrieval_service"] = retrieval
    monkeypatch.setattr(op, "load_entity_access_context",
                        AsyncMock(return_value=MagicMock(org_id="org", row_scopes=(), app_names={}, leaves_out=False)))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    state["graph_provider"].get_virtual_record_holders = AsyncMock(return_value={"v1": [{"id": "r1", "isDeleted": False}]})
    state["graph_provider"].get_record_query_rows = AsyncMock(return_value=[{"_key": "r1"}])
    _admit_only(monkeypatch, {"r1"})
    ok, text = await op.execute_find_records(state, text={"phrases": ["ERR_502"]})
    assert ok and ": at least 1 records you can open; with no filter" in text


def _text_alone_state(monkeypatch: pytest.MonkeyPatch, **turn: Any) -> dict[str, Any]:  # noqa: ANN401
    from app.modules.retrieval.lexical_search import LexicalHit, LexicalSearchResult

    state = _state()
    state.update(turn)
    retrieval = _retrieval({"status": "success", "searchResults": []})
    retrieval.search_lexical = AsyncMock(return_value=LexicalSearchResult(
        hits=[[LexicalHit("v1", "gateway timeout seen", 1.0)]], capped=[False], empty_query=[False]))
    retrieval.vector_db_service.exact_search_max_points = MagicMock(return_value=40_000)
    state["retrieval_service"] = retrieval
    monkeypatch.setattr(op, "load_entity_access_context",
                        AsyncMock(return_value=MagicMock(org_id="org", row_scopes=(), app_names={}, leaves_out=False)))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    return state


DEC = {"source_created_after_ms": 1_796_083_200_000}  # 2026-12-01


@pytest.mark.parametrize("turn", [
    {"filters": {"people": [{"ids": ["ada"]}]}},
    {TURN_TIME_RANGE_STATE_KEY: DEC},
])
async def test_text_alone_under_the_turns_people_or_dates_counts_no_phrase_over_every_record(
    monkeypatch: pytest.MonkeyPatch, turn: dict[str, Any],
) -> None:
    # The keyword index takes neither people nor dates: a count over every record would count records outside them.
    state = _text_alone_state(monkeypatch, **turn)
    ok, text = await op.execute_find_records(state, text={"phrases": ["gateway timeout"]})
    assert ok and ': not counted records you can open; a lookup over every record cannot keep to this' in text
    state["retrieval_service"].search_lexical.assert_not_awaited()


async def test_text_alone_ranks_inside_the_turns_people_and_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _text_alone_state(monkeypatch, filters={"people": [{"ids": ["ada"]}]}, user_id="user-1",
                              **{TURN_TIME_RANGE_STATE_KEY: DEC})
    await op.execute_find_records(state, text={"about": "gateway"})
    kwargs = state["retrieval_service"].search_with_filters.await_args.kwargs
    assert kwargs["time_range"] == DEC and kwargs["filter_groups"]["people"] == [{"ids": ["ada"]}]
    assert kwargs["people_self_user_id"] == "user-1"


async def test_a_search_narrowed_to_the_matches_takes_no_turn_filter_of_its_own() -> None:
    state = _state()
    state.update(filters={"people": [{"ids": ["ada"]}]}, user_id="user-1", **{TURN_TIME_RANGE_STATE_KEY: DEC})
    state["retrieval_service"] = _retrieval({"status": "success", "searchResults": [HIT]})
    searcher = op._TextSearcher(state, "org")
    await searcher.hybrid("q", ["v1"], exact=True, limit=5)
    kwargs = searcher.retrieval.search_with_filters.await_args.kwargs
    assert "time_range" not in kwargs and "people" not in kwargs["filter_groups"]
    assert await searcher.lexical("gateway", ["v1"]) == "lexical"


async def test_sources_with_text_alone_rank_inside_the_sources(world: dict[str, Any]) -> None:
    _, text = await op.execute_find_records(_state_with_search(), text={"about": "x"}, sources=["kb-1"])
    world["engine"].assert_awaited()
    assert world["matches"] is not None


def test_about_and_phrases_are_both_normalised_to_one_unicode_form() -> None:
    from app.modules.retrieval.record_query.model import TextPart

    decomposed = "cafe\u0301  latency"
    part = TextPart(about=decomposed, phrases=[decomposed])
    assert part.about == "caf\u00e9 latency" and part.phrases == ["caf\u00e9 latency"]


async def test_a_phrase_lookup_that_timed_out_before_finding_any_says_it_did_not_count(world: dict[str, Any]) -> None:
    world["outcome"] = TextOutcome(contains=[PhraseCount(phrase="refund", count=0, complete=False, reason="timeout")])
    _, text = await op.execute_find_records(_state_with_search(), where=WHERE, text={"phrases": ["refund"]})
    assert "at least 0" not in text
    assert ": not counted among the 2 matches searchable by text; the lookups timed out" in text


def _admit_only(monkeypatch: pytest.MonkeyPatch, readable: set[str]) -> None:
    async def admitted(provider: object, context: object, ids: list[str]) -> frozenset[str]:
        return frozenset(i for i in ids if i in readable)

    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)


@pytest.mark.parametrize("mode", [KnowledgeGraphMode.FULL, KnowledgeGraphMode.TAXONOMY])
async def test_text_alone_shows_people_and_companies_only_where_the_policy_does(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, mode: KnowledgeGraphMode,
) -> None:
    world["outcome"] = TextOutcome(ranked=["r9"], ranked_within=RankedWithin.SCOPE)
    state = _state_with_search()
    state.update({k: v for k, v in _state(mode).items() if k != "graph_provider"})
    state["graph_provider"].get_record_query_rows = AsyncMock(return_value=[{
        "_key": "r9", "recordName": "Refund policy", "people": [{"id": "u1", "name": "Ada Lovelace", "role": "ASSIGNED_TO"}],
        "organizations": [{"id": "o1", "name": "Acme Holdings"}],
    }])
    _admit_only(monkeypatch, {"r9"})
    ok, text = await op.execute_find_records(state, text={"about": "refund policy"})
    shown = mode is KnowledgeGraphMode.FULL
    assert ok and "Refund policy" in text
    assert ("Ada Lovelace" in text) is shown and ("Acme Holdings" in text) is shown


async def test_text_alone_lists_nothing_when_the_rows_that_say_which_are_archived_cannot_be_read(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    world["outcome"] = TextOutcome(ranked=["r9", "r8"], ranked_within=RankedWithin.SCOPE)
    state = _state_with_search()
    state["graph_provider"].get_record_query_rows = AsyncMock(side_effect=RuntimeError("store down"))
    remember = MagicMock()
    monkeypatch.setattr(op, "remember_record_ids", remember)
    _admit_only(monkeypatch, {"r9"})
    ok, text = await op.execute_find_records(state, text={"about": "refund policy"})
    assert (ok, text) == (False, op.LOOKUP_FAILED_MSG)
    remember.assert_not_called()


async def test_text_alone_counts_no_phrase_holder_the_answer_leaves_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the real text step: v2's only readable holder is archived, v3's is not readable, v1 holds a current page."""
    from app.modules.retrieval.lexical_search import LexicalHit, LexicalSearchResult

    state = _text_alone_state(monkeypatch)
    state["retrieval_service"].search_lexical = AsyncMock(return_value=LexicalSearchResult(
        hits=[[LexicalHit(v, "the roadmap", 1.0) for v in ("v1", "v2", "v3")]], capped=[False], empty_query=[False]))
    graph = state["graph_provider"]
    graph.get_virtual_record_holders = AsyncMock(return_value={
        "v1": [{"id": "r1", "isDeleted": False}, {"id": "r1-trashed", "isDeleted": True}],
        "v2": [{"id": "r2", "isDeleted": False}],
        "v3": [{"id": "r3", "isDeleted": False}],
    })
    graph.get_record_query_rows = AsyncMock(return_value=[
        {"_key": "r1", "contentState": "current"}, {"_key": "r2", "contentState": "archived"},
    ])
    _admit_only(monkeypatch, {"r1", "r2"})

    ok, text = await op.execute_find_records(state, text={"phrases": ["roadmap"]})

    assert ok and ": at least 1 records you can open; with no filter" in text
    assert graph.get_record_query_rows.await_args.kwargs["admitted"].ids == ("r1", "r2")


async def test_text_alone_leaves_archived_records_out_after_ranking_with_no_number(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    world["outcome"] = TextOutcome(ranked=["r9", "r8", "r7"], ranked_within=RankedWithin.SCOPE)
    state = _state_with_search()
    state["graph_provider"].get_record_query_rows = AsyncMock(return_value=[
        {"_key": "r9", "recordName": "Old roadmap", "recordType": "CONFLUENCE_PAGE", "contentState": "archived"},
        {"_key": "r8", "recordName": "Roadmap", "recordType": "CONFLUENCE_PAGE", "contentState": "current"},
        {"_key": "r7", "recordName": "Roadmap notes", "recordType": "FILE"},
    ])
    _admit_only(monkeypatch, {"r9", "r8", "r7"})

    ok, text = await op.execute_find_records(state, text={"about": "roadmap"})

    assert ok and "Old roadmap" not in text
    assert text.index('"Roadmap"') < text.index("Roadmap notes"), "the ranking keeps search's order"
    assert ('Archived pages are not listed; name a condition (such as source) and add describe: ["content_state"] '
            "to include them.") in text


# --- one reader for the whole question ----------------------------------------------------------------------------


def _service_agent_state() -> dict[str, Any]:
    """A service agent's run: its knowledge is read as the agent's own identity, not the person asking."""
    state = _state_with_search()
    state.update(service_agent=True, user_id="person", knowledge_user_id="agent")
    retrieval = state["retrieval_service"]
    retrieval.count_record_points = AsyncMock(return_value=2)
    retrieval.search_with_filters = AsyncMock(return_value={"status": "success", "searchResults": []})
    retrieval.search_lexical = AsyncMock(return_value=MagicMock())
    return state


def _readers(retrieval: MagicMock) -> list[str]:
    """The user id every retrieval call read as."""
    out = [c.args[1] for c in retrieval.count_record_points.await_args_list]
    out += [c.kwargs["user_id"] for c in retrieval.search_with_filters.await_args_list]
    out += [c.args[1] for c in retrieval.search_lexical.await_args_list]
    return out


async def _searched(world: dict[str, Any], state: dict[str, Any]) -> None:
    async def step(text: Any, matches: Any, searcher: Any, **kw: Any) -> TextOutcome:  # noqa: ANN401
        await searcher.count_points(["v1"])
        await searcher.hybrid("checkout", ["v1"], exact=True, limit=5)
        await searcher.lexical("checkout", ["v1"])
        return world["outcome"]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(op, "run_text_step", step)
        await op.execute_find_records(state, where=WHERE, text={"about": "checkout", "phrases": ["ERR_502"]})


async def test_the_text_step_reads_as_the_knowledge_reader_in_a_service_agent_run(world: dict[str, Any]) -> None:
    state = _service_agent_state()
    await _searched(world, state)
    retrieval = state["retrieval_service"]
    assert retrieval.count_record_points.await_count == 1 and retrieval.search_lexical.await_count == 1
    assert set(_readers(retrieval)) == {"agent"}
    # The engine's own permission reads (a mention too broad across the org) use the same reader.
    assert {c.kwargs["user_id"] for c in world["engine"].await_args_list} == {"agent"}


async def test_the_recall_search_reads_as_the_knowledge_reader(world: dict[str, Any]) -> None:
    state = _service_agent_state()
    search = op._search(state, MagicMock(org_id="org"))
    await search("checkout", None)
    assert _readers(state["retrieval_service"]) == ["agent"]


async def test_an_ordinary_run_still_reads_as_its_user(world: dict[str, Any]) -> None:
    state = _service_agent_state()
    state.pop("knowledge_user_id")
    state["service_agent"] = False
    await _searched(world, state)
    await op._search(state, MagicMock(org_id="org"))("checkout", None)
    assert set(_readers(state["retrieval_service"])) == {"person"}
