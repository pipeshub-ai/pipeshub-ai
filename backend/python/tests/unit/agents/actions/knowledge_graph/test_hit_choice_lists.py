"""Lists and numbers in a run whose search results the chat extension chooses among (``ChatExtension.hit_choice``): the files of a
person, topic or value follow the choice, and nothing says how many more there are, since the answer's label names what was
shown and not what was counted."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.ops import entity_search
from app.agents.actions.knowledge_graph.ops.entity_records import (
    execute_find_records_by_entity,
)
from app.agents.actions.knowledge_graph.ops.entity_search import (
    PARTLY_SEARCHED_NOTE,
    execute_search_by_entities,
    render_preamble,
)
from app.agents.actions.knowledge_graph.ops.people import (
    execute_find_records_by_person,
)
from app.agents.actions.knowledge_graph.ops.values import execute_find_records_by_value
from app.modules.agents.privacy.ledger import LabelLedger, bind_ledger
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.modules.named_entities.linking.candidates import Candidate, CandidateSource
from app.modules.named_entities.linking.records import (
    NEARBY,
    NameRecords,
    RecordScope,
)
from app.modules.named_entities.linking.service import LinkResult, LinkStatus
from app.modules.retrieval.entity_permissions import EntityRecordPage
from app.utils.pattern_match import PatternMatchCoverage
from tests.support.cursor_config import printed_cursor
from tests.support.hit_choice import NOTE, Notes, choosing

from . import test_entity_records as topic
from . import test_find_records_by_person as person
from . import test_find_records_by_value as value
from . import test_knowledge_graph_navigate as folder
from . import test_search_title_hits as content
from .test_entity_search import _candidate, _linking, _person, _result
from .test_entity_search import _state as _names_state
from .test_search_title_hits import _empty, _found, _match, _search

if TYPE_CHECKING:
    from collections.abc import Callable

patched, listing, env = topic.patched, person.listing, value.env


@pytest.fixture
def choose(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    return choosing(monkeypatch)


def _remembered(state: dict[str, Any]) -> set[str]:
    return set(state.get("known_record_ids") or ())


async def test_a_topic_s_files_follow_the_choice_and_nothing_is_counted(choose: Callable[..., None], patched: Any) -> None:  # noqa: ANN401
    _, pages, count = patched
    pages.return_value = EntityRecordPage(records=[topic._row(r) for r in ("r1", "r2", "r3")], next_offset=3)
    state = topic._state()
    _, plain = await execute_find_records_by_entity(state, "t1", entity_type="topic", limit=3)
    assert "306" in plain
    count.reset_mock()
    choose("r2")
    with bind_ledger(notes := Notes()):
        ok, text = await execute_find_records_by_entity(chosen := topic._state(), "t1", entity_type="topic", limit=3)
    assert ok
    assert [name in text for name in ("doc r1", "doc r2", "doc r3")] == [True, False, True]
    assert "2 shown" in text
    assert "306" not in text
    assert await topic._cursors().open(printed_cursor(text)) == 3
    assert text.endswith(NOTE)
    assert notes.records == _remembered(chosen) == {"r1", "r3"}
    count.assert_not_awaited()


async def test_a_page_left_with_no_file_offers_the_next_one_and_nothing_to_read(choose: Callable[..., None], patched: Any) -> None:  # noqa: ANN401
    _, pages, _ = patched
    pages.return_value = EntityRecordPage(records=[topic._row("r1")], next_offset=3)
    _, plain = await execute_find_records_by_entity(topic._state(), "t1", entity_type="topic", limit=3)
    assert "Next: " in plain
    choose("r1")
    ok, text = await execute_find_records_by_entity(topic._state(), "t1", entity_type="topic", limit=3)
    assert ok
    assert "0 shown" in text
    assert "Next: " not in text
    assert await topic._cursors().open(printed_cursor(text)) == 3


async def test_a_person_s_files_follow_the_choice(choose: Callable[..., None], listing: AsyncMock) -> None:
    listing.pages["u-d"] = EntityRecordPage(records=[person._row("r1"), person._row("r2")], next_offset=None)
    _, plain = await execute_find_records_by_person(person._state([person.DARSHAN]), "darshan@x.io")
    assert "That is all 2 readable" in plain
    choose("r2")
    with bind_ledger(notes := Notes()):
        ok, text = await execute_find_records_by_person(state := person._state([person.DARSHAN]), "darshan@x.io")
    assert ok
    assert "Ticket r1" in text
    assert "r2" not in text
    assert "That is all" not in text
    assert "Next: " in text
    assert text.endswith(NOTE)
    assert notes.records == _remembered(state) == {"r1"}
    choose("r1", "r2")
    _, none_left = await execute_find_records_by_person(person._state([person.DARSHAN]), "darshan@x.io")
    assert "Next: " not in none_left


async def test_the_files_with_a_value_follow_the_choice(choose: Callable[..., None], env: AsyncMock) -> None:
    ask = lambda state: execute_find_records_by_value(state, amount_min=50_000, currency="USD")  # noqa: E731
    _, plain = await ask(value._state(value._graph(value._rows(3))))
    assert "That is all 3." in plain
    choose("r001")
    with bind_ledger(notes := Notes()):
        ok, text = await ask(state := value._state(value._graph(value._rows(3))))
    assert ok
    assert value._listed(text) == ["r000", "r002"]
    assert "That is all" not in text
    assert "Next: " in text
    assert text.endswith(NOTE)
    assert notes.records == _remembered(state) == {"r000", "r002"}
    choose("r000", "r001", "r002")
    _, none_left = await ask(value._state(value._graph(value._rows(3))))
    assert "Next: " not in none_left


async def test_a_name_that_several_share_is_explained_without_their_numbers(
    choose: Callable[..., None], env: AsyncMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    value._linker(monkeypatch, "matched", accepted=[value._candidate("p-0", "Sam", "person")], namesakes=[_person("p-1", "Sam Lee", records=12)])

    async def ask() -> str:
        graph = value._graph(value._rows(1))
        ok, text = await execute_find_records_by_value(value._state(graph), name="Sam", amount_min=1)
        assert ok, text
        return text

    assert "Sam Lee (person, 12 records)" in await ask()
    choose()
    assert "Sam Lee (person)" in await ask()


async def test_a_folder_s_children_come_without_their_number(choose: Callable[..., None]) -> None:
    async def open_folder() -> str:
        state = folder._make_state()
        graph = state["graph_provider"]
        graph.get_user_by_user_id = AsyncMock(return_value={"_key": "user-key-1"})
        graph.get_knowledge_hub_breadcrumbs = AsyncMock(return_value=[])
        graph.get_knowledge_hub_node_access = AsyncMock(return_value=None)
        items = [folder._make_node_item("app1", "Wiki", node_type="app"), folder._make_node_item("app2", "Jira", node_type="app")]
        with patch(
            "app.agents.actions.knowledge_graph.navigator.KnowledgeHubService.get_nodes",
            new=AsyncMock(return_value=folder._make_knowledge_hub_response(items=items, total=57)),
        ):
            ok, text = await KnowledgeGraph(state=state).navigate()
        assert ok
        return text

    assert "Children 1-2 of 57:" in await open_folder()
    choose()
    assert "Children 1-2:" in await open_folder()


class TestSearchByEntities:
    """Its first lines tell what the names were taken for, before the search beneath makes its choice."""

    @staticmethod
    def _scope(note: str = "") -> RecordScope:
        return RecordScope(
            per_name=[NameRecords("Acme", ["r1", "r2"], True), NameRecords("Globex", ["r2"], True)], record_ids=["r2"],
            virtual_record_ids=["v2"], together={"r2": (NEARBY, 7)}, record_names={"r2": "Merger plan"}, note=note,
        )

    @staticmethod
    def _links() -> list[LinkResult]:
        return [_result(name, LinkStatus.MATCHED, accepted=[_candidate(f"e-{name}", name)]) for name in ("Acme", "Globex")]

    async def test_they_name_and_count_no_file(self, choose: Callable[..., None], monkeypatch: pytest.MonkeyPatch) -> None:
        asked = AsyncMock(side_effect=lambda _s, _q, **kwargs: kwargs["preamble"])
        monkeypatch.setattr(entity_search, "knowledge_graph_policy_in", lambda _s: value.full_mode(named_entities=True))
        monkeypatch.setattr(entity_search, "load_entity_access_context", AsyncMock(return_value=value._context()))
        monkeypatch.setattr(entity_search, "build_linker", lambda *_a, **_k: AsyncMock(link=AsyncMock(return_value=_linking(*self._links()))))
        monkeypatch.setattr(entity_search, "readable_records", AsyncMock(return_value=self._scope()))
        monkeypatch.setattr(entity_search, "execute_search", asked)

        async def run() -> tuple[str, set[str], set[str]]:
            with bind_ledger(notes := Notes()):
                text = await execute_search_by_entities(state := _names_state(), mentions=[{"name": "Acme"}, {"name": "Globex"}], match="all")
            assert isinstance(text, str)
            return text, notes.records, _remembered(state)

        text, noted, known = await run()
        assert "mentioned in 2 readable records" in text
        assert "Merger plan" in text
        assert noted == known == {"r2"}
        choose()
        text, noted, known = await run()
        assert "Acme" in text
        assert "Merger plan" not in text
        assert not re.search(r"\d", text)
        assert noted == known == set()

    @pytest.mark.parametrize("numbers", [True, False], ids=["with numbers", "without"])
    @pytest.mark.parametrize("says", ["the name", "partly searched", "alias", "namesakes", "left_out", "rejected", "unchecked"])
    async def test_what_they_say_is_in_the_answers_list_and_what_they_do_not_say_is_not(
        self, choose: Callable[..., None], monkeypatch: pytest.MonkeyPatch, says: str, numbers: bool,
    ) -> None:
        """r2 spells the name. Of r1 and r3 the lines say only that they are among those counted."""
        source = CandidateSource.ALIAS if says == "alias" else CandidateSource.EXACT
        link = _result("Lucas", LinkStatus.MATCHED, accepted=[Candidate("e1", "person", "Lucas", source, ({"_key": "r2"},), False)])
        if says in ("namesakes", "left_out", "rejected", "unchecked"):
            link = replace(link, **{says: [Candidate("e9", "person", "Lucas Berg", CandidateSource.PREFIX, ({"_key": "x9"},), False)]})
        ids = ["r1", "r2", "r3"]
        scope = RecordScope(
            per_name=[NameRecords("Lucas", ids, True)], record_ids=ids, virtual_record_ids=["v1", "v2", "v3"],
            note="Only 500 of the 731 were searched. " if says == "partly searched" else "",
        )
        monkeypatch.setattr(entity_search, "knowledge_graph_policy_in", lambda _s: value.full_mode(named_entities=True))
        monkeypatch.setattr(entity_search, "load_entity_access_context", AsyncMock(return_value=value._context()))
        monkeypatch.setattr(entity_search, "build_linker", lambda *_a, **_k: AsyncMock(link=AsyncMock(return_value=_linking(link))))
        monkeypatch.setattr(entity_search, "readable_records", AsyncMock(return_value=scope))
        monkeypatch.setattr(entity_search, "execute_search", AsyncMock(side_effect=lambda _s, _q, **kwargs: kwargs["preamble"]))
        if not numbers:
            choose()

        text = await execute_search_by_entities(state := _names_state(), mentions=[{"name": "Lucas"}])

        assert isinstance(text, str)
        assert ("mentioned in 3 readable records" in text) is numbers
        assert (PARTLY_SEARCHED_NOTE in text) is (says == "partly searched" and not numbers)
        assert ("Lucas Berg" in text) is (says in ("namesakes", "left_out", "rejected", "unchecked"))
        told = {"alias": ids, "partly searched": ["r1", "r2"]}.get(says, ["r1", "r2"] if numbers else ["r2"])
        expected: dict[str, Any] = {"recordIds": ids if numbers else told, "complete": "Lucas Berg" not in text}
        if numbers and told != ids:
            expected["counted"] = ["r3"]
        assert sources_read_of_state(state) == expected

    def test_neither_do_the_people_who_share_a_name(self) -> None:
        links = [LinkResult(_result("Lucas", LinkStatus.MATCHED).mention, status, accepted=accepted, namesakes=[_person("e1", "Lucas Adeyemi", records=12)])
                 for status, accepted in ((LinkStatus.MATCHED, [_person("e0", "Lucas")]), (LinkStatus.AMBIGUOUS, []))]
        links.append(LinkResult(links[0].mention, LinkStatus.AMBIGUOUS, unchecked=[_person("e2", "Lucas Berg")], namesakes=links[0].namesakes))
        say = lambda **how: render_preamble(_linking(*links), self._scope("Only 500 of the 731 were searched. "), match_all=False, notes=[], **how)  # noqa: E731
        assert say().count("12 records") == 3
        assert "731" in say()
        without = say(say_how_many=False).replace('entity_id="e0"', "")
        assert "Lucas Adeyemi" in without
        assert not re.search(r"\d", without)
        assert PARTLY_SEARCHED_NOTE in without
        assert entity_search.COUNT_NOTE not in without
        assert PARTLY_SEARCHED_NOTE not in render_preamble(_linking(*links), self._scope(), match_all=False, notes=[], say_how_many=False)


class TestTheNumbersOfASearch:
    @pytest.mark.parametrize("labelled", [False, True])
    async def test_a_result_cut_to_size_does_not_say_how_many_were_left_out(self, labelled: bool) -> None:
        records = {f"vr{n}": {"id": f"r{n}", "record_name": f"Doc {n}"} for n in range(9)}
        hits = [{"virtual_record_id": vrid, "block_index": 0, "score": 1 - n / 10} for n, vrid in enumerate(records)]
        found = {"status_code": 200, "searchResults": hits, "virtual_to_record_map": records}
        retrieval = AsyncMock(search_with_filters=AsyncMock(return_value=found))
        with (
            content._Rendering(None, max_chars=3_000), bind_ledger(Notes() if labelled else LabelLedger()),
            patch("app.modules.retrieval.context.builder.get_flattened_results", side_effect=lambda _r, _b, _o, _m, into, *_a, **_k: into.update(records) or hits),
            patch(
                "app.modules.retrieval.context.renderer.build_message_content_array",
                side_effect=lambda units, *_a, **_k: ([[{"type": "text", "text": "word " * 100}] for _ in units], MagicMock()),
            ),
        ):
            text = await content.execute_search(content._state(retrieval), "quarterly planning")
        head = next(line for line in text.splitlines() if "ranked sample" in line)
        assert "left out to fit the result size." in head
        assert ("Lower-ranked records left out" in head) is labelled
        assert bool(re.search(r"\d+ lower-ranked", head)) is not labelled

    @pytest.mark.parametrize("found", [_found, _empty])
    async def test_how_far_the_keyword_search_got_is_said_without_numbers(self, found: Callable[[], dict[str, Any]]) -> None:
        def cut_short(**_: Any) -> PatternMatchCoverage:  # noqa: ANN401
            return PatternMatchCoverage(sources={"a", "b", "c"}, timed_out={"a"})

        async def run(ledger: LabelLedger) -> str:
            with patch("app.agents.actions.knowledge_graph.ops.search.PatternMatchCoverage", cut_short), bind_ledger(ledger):
                text, _, _ = await _search(found(), None)
            return text

        assert "1 source(s) hit the time limit" in await run(LabelLedger())
        text = await run(Notes())
        assert "some sources hit the time limit" in text
        assert "source(s)" not in text


async def test_what_the_header_of_a_keyword_match_names_is_in_the_label() -> None:
    location = "Location: Drive (App ID: a1) -> Offers (Record Group ID: g7)"
    header = f"Record ID: g1\n{location}\nPath: from records/p1"
    found = {"vg1": {"id": "g1", "recordName": "Offer 7", "connector_id": "a1", "context_metadata": header}}

    async def merge(*, virtual_record_id_to_result: dict[str, Any], **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        virtual_record_id_to_result.update(found)
        return [{"virtual_record_id": "vg1", "score": 0.0, "source": "pattern_match"}]

    raw = [{"virtual_record_id": "vg1"}]
    with bind_ledger(notes := Notes()), patch.multiple(
        "app.agents.actions.knowledge_graph.ops.search", run_pattern_match_with_llm_grep=AsyncMock(return_value=raw),
        await_pattern_match=AsyncMock(return_value=raw), merge_pattern_match_results=merge,
    ):
        text, _, _ = await _search(_found(), None)
    assert "Offer 7" in text
    # The folder and the linked record count; the source it is in is no news to anyone who can open the record.
    named = notes.records | notes.nodes
    assert named >= {"g1", "p1", "g7"}
    assert "a1" not in named


class TestWhatTheChoiceSaysAtTheEnd:
    @pytest.mark.parametrize("extra", [{}, {"searchIncomplete": "1 of 3 parts failed."}])
    async def test_of_a_search_that_shows_nothing(self, choose: Callable[..., None], extra: dict[str, Any]) -> None:
        plain, _, _ = await _search({**_empty(), **extra}, None)
        assert NOTE not in json.loads(plain)["message"]
        choose("r1")
        for found in (_empty(), _found()):  # nothing found, and all of it left out
            text, _, _ = await _search({**found, **extra}, None)
            assert json.loads(text)["message"].endswith(NOTE)

    async def test_it_counts_in_the_size_of_the_result(self, choose: Callable[..., None]) -> None:
        plain, _, _ = await _search(_found(), None)
        names = [_match(f"t{i}", f"Plan {i}") for i in range(5)]
        whole, _, _ = await _search(_found(), names)
        choose()
        for size in range(len(plain) + len(NOTE), len(whole) + len(NOTE), 40):
            text, _, _ = await _search(_found(), names, max_chars=size)
            assert len(text) <= size
            assert text.endswith(NOTE)
