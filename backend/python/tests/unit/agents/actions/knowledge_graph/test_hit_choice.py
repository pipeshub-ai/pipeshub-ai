"""A chat extension's choice of which matches a search shows (``ChatExtension.hit_choice``): what it leaves out is not
shown, counted, remembered or in the answer's label, whichever way the search came to it; without one nothing changes."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.agents.actions.knowledge_graph.ops import (
    entity_discovery,
    entity_filters,
    listing,
)
from app.agents.actions.knowledge_graph.ops.entity_discovery import (
    execute_search_entities,
)
from app.agents.actions.knowledge_graph.ops.listing import execute_list_files
from app.agents.actions.knowledge_graph.ops.outside_dates import OutsideDatesRecord
from app.agents.actions.knowledge_graph.ops.timeline import _choose, _PeriodHits
from app.modules.agents.chat_extension import ChatExtension
from app.modules.agents.privacy.ledger import LabelLedger, bind_ledger
from app.modules.retrieval.context.builder import KnowledgeContextBuilder
from app.modules.retrieval.context.hit_choice import (
    hit_records,
    keep_shown_locations,
    within_choice,
)
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityHit,
    EntitySearchHits,
)
from app.modules.retrieval.turn_filters import TURN_TIME_RANGE_STATE_KEY
from tests.support.hit_choice import NOTE, LeavesOut, Notes, choosing

from .policy_fakes import full_mode
from .test_listing_row_scope import _graph, _ids
from .test_listing_row_scope import _state as _listing_state
from .test_search_title_hits import CONTENT_TEXT, _found, _match, _search
from .test_timeline import _Corpus, _run
from .test_timeline import _state as _timeline_state

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence


@pytest.fixture
def choose(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    return choosing(monkeypatch)


async def test_the_default_shows_every_match(choose: Callable[..., None]) -> None:
    assert ChatExtension().hit_choice({}) is None
    result, state, _ = await _search(_found(), [_match("r2")])
    assert "Record ID: r2" in result
    assert "r2" in state["known_record_ids"]


async def test_a_match_left_out_is_neither_shown_nor_remembered_nor_labelled(choose: Callable[..., None]) -> None:
    choose("r2")
    with bind_ledger(notes := Notes()):
        result, state, _ = await _search(_found(), [_match("r2"), _match("r3", "Budget planning")])
    assert "Record ID: r3" in result
    assert "r2" not in result
    assert "r2" not in state["known_record_ids"]
    assert notes.records == {"r1", "r3"}


async def test_with_every_match_left_out_the_search_answers_like_an_empty_one(choose: Callable[..., None]) -> None:
    choose("r1", "r2")
    with bind_ledger(notes := Notes()):
        result, _, _ = await _search(_found(), [_match("r2")])
    assert "No results found" in result
    assert notes.records == set()


async def test_a_keyword_match_follows_the_same_choice(choose: Callable[..., None]) -> None:
    choose("g2")
    records = {"vg1": {"id": "g1", "recordName": "Open report"}, "vg2": {"id": "g2", "recordName": "Closed report"}}
    with bind_ledger(notes := Notes()), _grep([{"virtual_record_id": "vg1"}, {"virtual_record_id": "vg2"}], records):
        result, _, _ = await _search(_found(), None)
    assert "Open report" in result
    assert "Closed report" not in result
    assert "g2" not in notes.records
    assert "g1" in notes.records


async def test_keyword_matches_that_could_not_be_chosen_from_are_not_shown(choose: Callable[..., None]) -> None:
    choose()
    records = {"vg1": {"id": "g1", "recordName": "Open report"}}
    beside = AsyncMock(side_effect=lambda ids: {}["down"] if "g1" in ids else None)
    with (
        bind_ledger(notes := Notes()), _grep([{"virtual_record_id": "vg1"}], records), patch.object(LeavesOut, "beside", beside),
    ):
        result, state, _ = await _search(_found(), None)
    assert CONTENT_TEXT in result
    assert "Open report" not in result
    assert "g1" not in notes.records | set(state["known_record_ids"])


def _grep(raw: list[dict[str, Any]], records: dict[str, dict[str, Any]]) -> Any:  # noqa: ANN401
    """The search's keyword matches, stubbed: ``raw`` found, ``records`` read for them."""
    async def merge(*, virtual_record_id_to_result: dict[str, Any], **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        virtual_record_id_to_result.update(records)
        return [dict(entry, score=0.0, source="pattern_match") for entry in raw]

    mod = "app.agents.actions.knowledge_graph.ops.search"
    return patch.multiple(
        mod, run_pattern_match_with_llm_grep=AsyncMock(return_value=raw), await_pattern_match=AsyncMock(return_value=raw),
        merge_pattern_match_results=merge,
    )


@pytest.mark.parametrize(("labelled", "chosen"), [(False, False), (True, False), (True, True)])
async def test_matches_nobody_names_are_not_counted_in_an_answer_with_a_label(
    choose: Callable[..., None], labelled: bool, chosen: bool,
) -> None:
    # The label doesn't name what is only counted, and somebody who reads the answer may not be able to open it: a choice
    # knows the people the chat names, not everyone who reads it.
    if chosen:
        choose("g0", "g1", "g2")
    raw = [{"virtual_record_id": f"vg{n}"} for n in range(60)]
    records = {f"vg{n}": {"id": f"g{n}", "recordName": f"Report {n} " + "x" * 160} for n in range(60)}
    with bind_ledger(Notes() if labelled else LabelLedger()), _grep(raw, records):
        result, _, _ = await _search(_found(), None)
    line = next(line for line in result.splitlines() if "not listed" in line)
    if labelled:
        assert line == "More keyword-matched records not listed."
    else:
        assert re.fullmatch(r"\d+ more keyword-matched records not listed\.", line)


async def test_the_result_ends_with_what_the_choice_says(choose: Callable[..., None]) -> None:
    plain, _, _ = await _search(_found(), None)
    assert NOTE.strip() not in plain
    choose()
    shown, _, _ = await _search(_found(), None)
    assert shown == plain + NOTE
    only_names, _, _ = await _search({"status_code": 200, "searchResults": [], "virtual_to_record_map": {}}, [_match("r2")])
    assert "1 record matches by name" in only_names
    assert only_names.endswith(NOTE)


async def test_a_timeline_makes_one_choice_with_each_period_s_best_among_the_best(choose: Callable[..., None]) -> None:
    v = lambda *names: [{"virtual_record_id": f"v{n}"} for n in names]  # noqa: E731
    part = {"virtual_record_id": "part-7", "metadata": {"virtualRecordId": "v1"}}
    hits = [
        _PeriodHits(None, v(1, 2), {"v1": {"id": "r1"}, "v2": {"id": "r2"}}),
        _PeriodHits(None, [], {}),
        # A passage of a file stored in parts names the part first; its record is under the file's id.
        _PeriodHits(None, [*v(3), part, *v(2)],
                    {"v3": {"id": "r3"}, "v1": {"id": "r1"}, "v2": {"id": "r2"}}),
    ]
    assert await _choose({}, hits) is None
    assert [len(h.results) for h in hits] == [2, 0, 3]
    choose("r2")
    choice = await _choose({}, hits)
    assert choice.asked == [(["r1", "r3", "r2", "r1", "r2"], 2)]
    assert [h.results for h in hits] == [v(1), [], [*v(3), part]]
    assert [set(h.records) for h in hits] == [{"v1"}, set(), {"v3", "v1"}]


def _outside(vrid: str, record_id: str, name: str) -> OutsideDatesRecord:
    return OutsideDatesRecord(vrid, record_id, {"_key": record_id, "recordName": name, "sourceCreatedAtTimestamp": 1})


async def test_a_timeline_shows_what_the_choice_shows_and_ends_with_what_it_says(choose: Callable[..., None]) -> None:
    corpus = _Corpus({"mar": "2026-03-03", "apr": "2026-04-09", "apr2": "2026-04-10"}, scores={"apr2": 0.1}, docs={
        v: {"_key": f"rec-{v}"} for v in ("mar", "apr", "apr2")
    })
    outside = [_outside("old", "rec-old", "Old thread"), _outside("older", "rec-older", "Older thread")]
    mod = "app.agents.actions.knowledge_graph.ops.timeline"

    async def run() -> tuple[str, dict[str, Any], set[str]]:
        state = _timeline_state(corpus)
        with (
            bind_ledger(notes := Notes()), patch(f"{mod}.wants_outside_dates", return_value=True),
            patch(f"{mod}.pick_outside_dates", return_value=list(outside)),
        ):
            return await _run(corpus, state, start="2026-03-01", end="2026-04-30"), state, notes.records

    plain, _, _ = await run()
    assert all(name in plain for name in ("Thread mar", "Thread apr2", "Old thread", "Older thread"))
    choose("rec-apr2", "rec-old")
    text, state, noted = await run()
    assert all(name in text for name in ("Thread mar", "Thread apr", "Older thread"))
    assert "apr2" not in text
    assert "Old thread" not in text
    assert text.endswith(NOTE)
    assert noted == set(state["known_record_ids"]) == {"rec-mar", "rec-apr", "rec-older"}


async def test_the_builder_is_handed_the_choice_of_the_search(choose: Callable[..., None]) -> None:
    choose()
    built: list[Any] = []
    build = KnowledgeContextBuilder.build

    async def noted(self: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        built.append(self._choice)
        return await build(self, *args, **kwargs)

    with patch.object(KnowledgeContextBuilder, "build", noted):
        await _run(_Corpus({"mar": "2026-03-03"}, docs={"mar": {"_key": "rec-mar"}}), start="2026-03-01", end="2026-04-30")
        await _search(_found(), None)
    assert [type(c) for c in built] == [LeavesOut, LeavesOut]


async def test_files_outside_the_dates_follow_the_choice_of_the_search(choose: Callable[..., None]) -> None:
    found = [_outside("v8", "r8", "Old plan"), _outside("v9", "r9", "Older plan")]
    mod = "app.agents.actions.knowledge_graph.ops.search"

    async def run() -> tuple[str, dict[str, Any]]:
        with patch(f"{mod}.wants_outside_dates", return_value=True), \
                patch(f"{mod}._outside_dates_found", AsyncMock(return_value=list(found))):
            text, state, _ = await _search(
                _found(), None, state_extra={TURN_TIME_RANGE_STATE_KEY: {"source_created_after_ms": 5}},
            )
        return text, state

    plain, _ = await run()
    assert "Old plan" in plain
    assert "Older plan" in plain
    choose("r8")
    text, state = await run()
    assert "Old plan" not in text
    assert "Older plan" in text
    assert "r8" not in state["known_record_ids"]


async def test_a_person_or_topic_keeps_the_records_that_may_be_shown(choose: Callable[..., None]) -> None:
    choose("r2", "group-2")
    hit = lambda i, kind, *keys, **more: EntityHit(i, kind, i, 1.0, [{"_key": k} for k in keys], more_records=False, **more)  # noqa: E731
    hits = EntitySearchHits([
        hit("ben", "person", "r2", "r1"), hit("closed", "person", "r2"), hit("no-records", "department"),
        hit("also-in-r1", "topic", "r2", named_by=("r2", "r1")), hit("only-in-r2", "topic", "r1", named_by=("r2",)),
        hit("r2", "record"), hit("r1", "record"), hit("group-1", "record_group", "r1", "r2"), hit("group-2", "record_group", "r1"),
    ])
    expected = [("ben", ["r1"], ()), ("no-records", [], ()), ("also-in-r1", [], ("r1",)), ("r1", [], ()), ("group-1", ["r1"], ())]
    hits.timed_out, hits.cut = True, [hit("past-the-limit", "topic")]
    # Where only some sources may be named, too: that time ran out, and that more matched, still reaches the model.
    listed, _ = entity_discovery._listable_hits(hits, frozenset({"kb-1"}))
    for search in (hits, listed):
        kept = await entity_discovery._chosen(edition_services.chat_extension().hit_choice({}), search)
        # A group outside the sources that may be named is left out before.
        assert [(h.entity_id, [r["_key"] for r in h.records], h.named_by) for h in kept] == [
            e for e in expected if e[0] != "group-1" or search is hits
        ]
        assert (kept.timed_out, [h.entity_id for h in kept.cut]) == (True, ["past-the-limit"])


async def test_the_first_hit_decides_by_the_records_its_name_can_be_read_in(choose: Callable[..., None]) -> None:
    person = EntityHit("p", "person", "Ben", 1.0, [{"_key": "r1"}, {"_key": "r2"}], more_records=False)
    topic = EntityHit("t", "topic", "Merger", 0.9, [{"_key": "r3"}], more_records=False, named_by=("r8", "r9"))
    file = EntityHit("f", "record", "Plan", 0.8, [], more_records=False)
    asked: list[set[str]] = []

    class Asked(LeavesOut):
        async def beside(self, record_ids: Collection[str]) -> set[str] | None:
            asked.append(set(record_ids))
            return set(record_ids)

    for first in (person, topic, file):
        await entity_discovery._chosen(Asked(), [first, *(h for h in (person, topic, file) if h is not first)])
    everything = {"r1", "r2", "r3", "r8", "r9", "f"}
    assert asked == [{"r1", "r2"}, everything, {"r8", "r9"}, everything, {"f"}, everything]
    assert await entity_discovery._chosen(Asked(), []) == []


async def test_the_best_match_is_judged_by_more_of_its_records_than_are_listed() -> None:
    person = lambda name, *keys: EntityHit(name, "person", name, 1.0, [{"_key": k} for k in keys], more_records=True)  # noqa: E731
    read: list[str] = []

    async def wider(hit: EntityHit) -> EntityHit:
        read.append(hit.entity_id)
        return replace(hit, records=[{"_key": f"r{n}"} for n in range(20)])

    # Their newest few are their own: the newest of the others stand in the list, no more of them than before.
    hits = EntitySearchHits([person("ben", "r0", "r1", "r2"), person("eva", "r1", "r30")], cut=[person("cut")])
    kept = await entity_discovery._chosen(LeavesOut("r0", "r1", "r2", "r4"), hits, wider)
    assert [(h.entity_id, [r["_key"] for r in h.records]) for h in kept] == [("ben", ["r3", "r5", "r6"]), ("eva", ["r30"])]
    assert [h.entity_id for h in kept.cut] == ["cut"]
    assert read == ["ben"]

    class ShowsAll(LeavesOut):
        chooses = False

        async def beside(self, record_ids: Collection[str]) -> set[str] | None:
            return None

    assert await entity_discovery._chosen(ShowsAll(), hits, wider) is hits
    assert read == ["ben"]


@pytest.mark.parametrize("found", [True, False])
async def test_only_the_first_match_shown_is_read_wider(choose: Callable[..., None], found: bool) -> None:
    choose("rec-7")
    more = AsyncMock(side_effect=lambda _graph, _context, hit: hit)
    with patch.object(entity_discovery, "with_more_records", more):
        await _search_topics([_topic(0), _topic(1)] if found else [], others=[_topic(7), _topic(8)], entity_types=["category"])
    assert [call.args[2].entity_id for call in more.await_args_list] == (["t0"] if found else ["t7"])


def test_more_matches_are_counted_only_for_the_person_asking() -> None:
    cut = [EntityHit(f"t{n}", "topic", f"T{n}", 1.0, [], more_records=False) for n in range(3)]
    counted: dict[str, Any] = {}
    entity_discovery._mark_more(counted, cut)
    assert counted["moreByType"] == {"topic": 3}
    said: dict[str, Any] = {}
    entity_discovery._mark_more(said, cut, say_how_many=False)
    assert said["more"] is True
    assert not any(c.isdigit() for c in json.dumps(said))
    nothing: dict[str, Any] = {}
    entity_discovery._mark_more(nothing, [], say_how_many=False)
    assert nothing == {}


async def test_a_name_search_leaves_the_file_out_and_shows_no_total(choose: Callable[..., None]) -> None:
    state = lambda: _listing_state(_graph(), {"apps": [], "kb": ["kb-hr", "kb-finance"]})  # noqa: E731
    _, before = await execute_list_files(state(), query="budget")
    assert _ids(before) == {"hr-1", "hr-2", "fin-1"}
    choose("fin-1")
    with bind_ledger(notes := Notes()):
        ok, text = await execute_list_files(state(), query="budget")
    assert ok is True
    assert _ids(text) == {"hr-1", "hr-2"}
    assert "Found 2 items" in text
    assert "fin-1" not in notes.records


async def test_a_name_search_that_was_chosen_from_gives_no_total(choose: Callable[..., None]) -> None:
    render = listing._render_flat_text
    for chosen in (False, True):
        if chosen:
            choose("fin-1")
        with patch.object(listing, "_render_flat_text", side_effect=render) as rendered:
            await execute_list_files(_listing_state(_graph(), {"apps": [], "kb": ["kb-hr", "kb-finance"]}), query="budget")
        # None: with the hub's own total, which counts what was left out.
        assert (rendered.call_args.kwargs["more_matches"] is None) is not chosen


async def test_the_files_named_in_full_are_the_best_matches_of_a_name_search() -> None:
    named = (("a", "Budget 2026"), ("b", "budget"), ("c", "Old budget"), ("d", "Budget"))
    items = [SimpleNamespace(id=i, name=n) for i, n in named]
    choice = LeavesOut("c")
    assert [i.id for i in await listing._chosen(choice, items, " Budget ")] == ["a", "b", "d"]
    assert choice.asked == [(["b", "d", "a", "c"], 2)]
    choice = LeavesOut("a")
    assert [i.id for i in await listing._chosen(choice, items, "budg")] == ["b", "c", "d"]
    assert choice.asked == []


async def test_a_search_by_name_says_what_the_choice_says_and_a_plain_listing_makes_none(choose: Callable[..., None]) -> None:
    state = lambda: _listing_state(_graph(), {"apps": [], "kb": ["kb-hr", "kb-finance"]})  # noqa: E731
    _, before = await execute_list_files(state())
    choose("fin-1")
    _, text = await execute_list_files(state(), query="budget")
    assert text.endswith(NOTE.strip())
    for words in (None, "  "):
        _, text = await execute_list_files(state(), query=words)
        assert text == before


def _topic(n: int) -> EntityHit:
    row = lambda key: {"_key": key, "recordName": f"doc {key}", "recordType": "FILE", "connectorId": "kb-1"}  # noqa: E731
    return EntityHit(f"t{n}", "topic", f"Topic {n}", 1.0 - n / 100, [row(f"rec-{n}"), row(f"more-{n}")], more_records=False)


async def _search_topics(
    hits: list[EntityHit], *, others: Sequence[EntityHit] = (), cut: Sequence[EntityHit] = (), **arguments: Any,  # noqa: ANN401
) -> str:
    store = MagicMock(dense_similarities=AsyncMock(side_effect=lambda _q, names: [0.9] * len(names)))
    context = EntityAccessContext(
        org_id="o1", user_key="ukey", app_level_app_ids=frozenset({"kb-1"}), record_level_app_ids=frozenset(),
        record_group_ids=frozenset(), app_names={"kb-1": "Team KB"},
    )
    with (
        patch.object(entity_filters, "get_entity_access_context", AsyncMock(return_value=context)),
        patch.object(entity_discovery, "search_entities_for_user", AsyncMock(return_value=EntitySearchHits(hits, cut=cut))),
        patch.object(entity_discovery, "_other_type_matches", AsyncMock(return_value=entity_discovery._OtherTypes(list(others)))),
        patch.object(entity_discovery, "knowledge_graph_policy_in", lambda _state: full_mode()),
    ):
        ok, text = await execute_search_entities(
            {"graph_provider": MagicMock(), "entity_vector_store": store, "org_id": "o1", "user_id": "u1"}, "topic", **arguments,
        )
    assert ok, text
    return text


async def test_matches_of_other_types_follow_the_choice_too(choose: Callable[..., None]) -> None:
    others = [_topic(7), _topic(8)]
    text = await _search_topics([_topic(0)], others=others, entity_types=["category"])
    assert [hit["name"] for hit in json.loads(text)["otherTypeMatches"]] == ["Topic 7", "Topic 8"]
    choose("rec-7", "more-7", "more-8")
    text = await _search_topics([_topic(0)], others=others, entity_types=["category"])
    assert [hit["name"] for hit in json.loads(text)["otherTypeMatches"]] == ["Topic 8"]


@pytest.mark.parametrize("closed", [None, ("rec-1", "more-1")])
async def test_every_topic_listed_has_a_record_that_names_it_in_the_label(
    choose: Callable[..., None], closed: tuple[str, ...] | None,
) -> None:
    if closed:
        choose(*closed)
    with bind_ledger(notes := Notes()):
        text = await _search_topics([_topic(n) for n in range(6)])
    listed = {n for n in range(6) if f"Topic {n}" in text}
    assert listed == ({0, 2, 3, 4, 5} if closed else set(range(6)))
    assert {f"rec-{n}" for n in listed} <= notes.records
    # Those listed with their records name all of them, the others one.
    assert {f"more-{n}" for n in listed} & notes.records == {f"more-{n}" for n in sorted(listed)[:3]}
    assert not closed or not notes.records & set(closed)
    assert json.loads(text).get("choiceNote") == (NOTE.strip() if closed else None)


async def test_with_a_choice_the_result_says_that_more_match_but_not_how_many(choose: Callable[..., None]) -> None:
    cut = [_topic(n) for n in range(6, 9)]
    assert json.loads(await _search_topics([_topic(0)], cut=cut))["moreByType"] == {"topic": 3}
    choose()
    said = json.loads(await _search_topics([_topic(0)], cut=cut))
    assert (said["more"], "moreByType" in said) == (True, False)
    assert not any(c.isdigit() for c in said["moreNote"])


async def test_a_group_listed_by_its_name_is_in_the_label() -> None:
    context = EntityAccessContext(
        org_id="o1", user_key="ukey", app_level_app_ids=frozenset(), record_level_app_ids=frozenset(),
        record_group_ids=frozenset(), app_names={},
    )
    with bind_ledger(notes := Notes()):
        entity_discovery._show({}, context, [EntityHit("space-1", "record_group", "Launch", 1.0, [], more_records=False)], with_kind=False)
    assert (notes.records, notes.nodes) == (set(), {"space-1"})


async def test_a_topic_known_from_a_file_beyond_the_newest_three_is_that_file_s(choose: Callable[..., None]) -> None:
    hit = EntityHit("t1", "topic", "Merger", 1.0, [{"_key": "r1"}], more_records=True, named_by=("r9", "r1"))
    choose("r9", "r1")
    assert await entity_discovery._chosen(edition_services.chat_extension().hit_choice({}), [hit]) == []
    context = EntityAccessContext(
        org_id="o1", user_key="ukey", app_level_app_ids=frozenset(), record_level_app_ids=frozenset(),
        record_group_ids=frozenset(), app_names={},
    )
    with bind_ledger(notes := Notes()):
        entity_discovery._show({}, context, [hit], with_kind=False)
    assert notes.records == {"r1", "r9"}


async def test_a_file_s_folder_is_named_only_when_the_choice_shows_it() -> None:
    line = "Location: Drive (App ID: closed-app) -> Layoffs (Record Group ID: {}) -> Drafts (Record ID: {})\n"
    def record(group: str, folder: str) -> dict[str, Any]:
        return {"context_metadata": f"Record ID: r1\n{line.format(group, folder)}Summary: Location: here"}
    open_one, closed_group, closed_folder = record("g1", "f1"), record("g2", "f1"), record("g1", "f2")
    before = open_one["context_metadata"]
    no_location, no_text = {"context_metadata": "Record ID: r1\nMIME Type: x"}, {"id": "r9"}
    records = [open_one, closed_group, closed_folder, no_location, no_text, None]
    await keep_shown_locations(None, records)
    assert closed_group["context_metadata"] != closed_folder["context_metadata"]
    # Everyone who can open a file sees the app it is in.
    await keep_shown_locations(LeavesOut("closed-app", "g2", "f2"), records)
    assert open_one["context_metadata"] == before
    assert closed_group["context_metadata"] == closed_folder["context_metadata"] == "Record ID: r1\nSummary: Location: here"
    assert no_location == {"context_metadata": "Record ID: r1\nMIME Type: x"}
    last = {"context_metadata": f"Record ID: r1\n{line.format('g2', 'f1').strip()}"}
    await keep_shown_locations(LeavesOut("g2"), [last])
    assert last == {"context_metadata": "Record ID: r1"}
    waiting = {"context": f"Record ID: r1\n{line.format('g2', 'f1').strip()}"}
    await keep_shown_locations(LeavesOut("g2"), [waiting], text="context")
    assert waiting == {"context": "Record ID: r1"}


async def test_the_builder_holds_the_choice_for_what_a_header_names() -> None:
    mod = "app.modules.retrieval.context.builder"
    units = [{"virtual_record_id": "v1", "block_index": 0, "block_type": "text", "content": "x", "score": 1.0}]
    records = {"v1": {"id": "r1", "context_metadata": "Record ID: r1\nLocation: A (Record Group ID: g2)\n", "block_containers": {"blocks": []}}}

    async def flatten(_r: Any, _b: Any, _o: Any, _m: Any, into: dict[str, Any], *_a: Any, **_k: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        into.update(records)
        return units

    with (
        patch(f"{mod}.get_flattened_results", flatten),
        patch(f"{mod}.enrich_records_with_graph_context", new_callable=AsyncMock) as related,
        patch(f"{mod}.enrich_records_with_address_links", new_callable=AsyncMock) as linked,
    ):
        built = await KnowledgeContextBuilder(
            blob_store=MagicMock(), graph_provider=MagicMock(), org_id="o1", user_id="u1", choice=LeavesOut("r2", "g2"),
        ).build([], {}, is_multimodal_llm=False)
    for call in (related, linked):
        assert await call.await_args.kwargs["admit_ids"]({"r1", "r2"}) == {"r1"}
    assert built.virtual_record_id_to_result["v1"]["context_metadata"] == "Record ID: r1\n"

    class NamesWhatBelongsToIt(LeavesOut):
        async def named(self, ids: Collection[str]) -> set[str] | None:
            return None

    records["v1"]["context_metadata"] = "Record ID: r1\nLocation: A (Record Group ID: g2)\n"
    with (
        patch(f"{mod}.get_flattened_results", flatten),
        patch(f"{mod}.enrich_records_with_graph_context", new_callable=AsyncMock) as related,
        patch(f"{mod}.enrich_records_with_address_links", new_callable=AsyncMock) as linked,
    ):
        built = await KnowledgeContextBuilder(
            blob_store=MagicMock(), graph_provider=MagicMock(), org_id="o1", user_id="u1", choice=NamesWhatBelongsToIt("r2", "g2"),
        ).build([], {}, is_multimodal_llm=False)
    # An attachment or a sub-page is part of what is shown; the folder it lies in and a page that links to it are not.
    assert await related.await_args.kwargs["admit_ids"]({"r1", "r2"}) is None
    assert await linked.await_args.kwargs["admit_ids"]({"r1", "r2"}) == {"r1"}
    assert built.virtual_record_id_to_result["v1"]["context_metadata"] == "Record ID: r1\n"


async def test_what_the_turn_s_own_filters_admit_is_asked_first() -> None:
    asked: list[set[str]] = []

    async def admit(ids: set[str]) -> set[str] | None:
        asked.append(set(ids))
        return ids - {"r3"}

    assert within_choice(None, admit) is admit
    assert await within_choice(LeavesOut("r2"), admit)({"r1", "r2", "r3"}) == {"r1"}
    assert asked == [{"r1", "r2", "r3"}]

    async def no_filter(_ids: set[str]) -> set[str] | None:
        return None

    assert await within_choice(LeavesOut("r2"), no_filter)({"r1", "r2"}) == {"r1"}

    class NamesAll(LeavesOut):
        async def named(self, ids: Collection[str]) -> set[str] | None:
            return None

    # A choice that names everything takes nothing from the turn's own filters.
    assert await within_choice(NamesAll(), admit)({"r1", "r2", "r3"}) == {"r1", "r2"}
    assert await within_choice(NamesAll(), no_filter)({"r1", "r2"}) is None


def test_a_passage_s_record_is_read_from_either_shape() -> None:
    of = hit_records({"v1": {"id": "r1"}, "v2": {"_key": "r2"}})
    assert of({"virtual_record_id": "v1"}) == {"r1"}
    assert of({"metadata": {"virtualRecordId": "v2"}}) == {"r2"}
    assert of({"metadata": {"virtualRecordId": "gone"}}) == set()
    # A passage of a file stored in parts: the part it is read from, and the file it is about.
    assert of({"virtual_record_id": "part-3", "metadata": {"virtualRecordId": "v1"}}) == {"r1"}
