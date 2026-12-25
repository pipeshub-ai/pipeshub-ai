"""A narrowing whose ids do not fit one query: one search per chunk, one merged answer.

The default (no chunks) is the old path: one search, its answer returned as it is.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.exceptions.fastapi_responses import Status
from app.modules.retrieval.narrowing_chunks import (
    candidate_virtual_ids,
    join_flags,
    lost_to_storage,
    merge_chunk_responses,
)
from app.modules.retrieval.selection_scope import VectorNarrowing
from app.services.graph_db.interface.graph_db_provider import AccessibleContainers

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterator

OK = Status.SUCCESS.value


def _hit(point: str, score: float, rid: str) -> dict:
    return {"score": score, "content": point, "metadata": {"point_id": point, "recordId": rid, "virtualRecordId": f"v-{rid}"}}


def _answer(hits: list[dict], **extra) -> dict:
    rids = list(dict.fromkeys(h["metadata"]["recordId"] for h in hits))
    return {
        "searchResults": hits,
        "records": [{"_key": r} for r in rids],
        "virtual_to_record_map": {f"v-{r}": r for r in rids},
        "status": OK,
        "status_code": 200,
        **extra,
    }


def _nothing(status: Status = Status.EMPTY_RESPONSE) -> dict:
    return {"searchResults": [], "records": [], "status": status.value, "status_code": 200}


class TestMergeChunkResponses:
    def test_hits_of_all_chunks_ranked_by_score_and_cut_to_the_limit(self) -> None:
        a = _answer([_hit("p1", 0.5, "r1"), _hit("p2", 0.9, "r2")])
        b = _answer([_hit("p3", 0.7, "r3"), _hit("p4", 0.1, "r4")])
        out = merge_chunk_responses([a, b], 3)
        assert [h["metadata"]["point_id"] for h in out["searchResults"]] == ["p2", "p3", "p1"]
        assert [r["_key"] for r in out["records"]] == ["r2", "r3", "r1"]
        assert set(out["virtual_to_record_map"]) == {"v-r1", "v-r2", "v-r3", "v-r4"}

    def test_a_point_seen_in_two_chunks_is_kept_once(self) -> None:
        a = _answer([_hit("p1", 0.5, "r1")])
        out = merge_chunk_responses([a, _answer([_hit("p1", 0.5, "r1")])], 10)
        assert len(out["searchResults"]) == 1 and len(out["records"]) == 1

    def test_ties_keep_the_chunk_order(self) -> None:
        a = _answer([_hit("pa", 0.5, "ra")])
        b = _answer([_hit("pb", 0.5, "rb")])
        out = merge_chunk_responses([a, b], 10)
        assert [h["metadata"]["point_id"] for h in out["searchResults"]] == ["pa", "pb"]

    def test_a_chunk_that_found_nothing_does_not_hide_the_others(self) -> None:
        for nothing in (_nothing(), _nothing(Status.ACCESSIBLE_RECORDS_NOT_FOUND)):
            out = merge_chunk_responses([nothing, _answer([_hit("p1", 0.5, "r1")])], 10)
            assert out["status"] == OK and len(out["searchResults"]) == 1

    def test_all_chunks_empty_gives_the_first_answer(self) -> None:
        first = _nothing()
        out = merge_chunk_responses([first, _nothing(Status.ACCESSIBLE_RECORDS_NOT_FOUND)], 10)
        assert out["status"] == Status.EMPTY_RESPONSE.value and out["searchResults"] == []

    @pytest.mark.parametrize("position", [0, 1])
    def test_a_failed_chunk_is_returned_as_it_is_never_merged_away(self, position: int) -> None:
        failed = {"status": Status.ERROR.value, "status_code": 500, "searchResults": []}
        answers = [_answer([_hit("p1", 0.5, "r1")])]
        answers.insert(position, failed)
        assert merge_chunk_responses(answers, 10) is failed

    def test_flags_are_joined_and_omitted_passages_summed(self) -> None:
        a = _answer([_hit("p1", 0.5, "r1")], searchIncomplete=True, omittedPassages={"r1": 2})
        b = _answer([_hit("p2", 0.4, "r2")], narrowingIncomplete=True, omittedPassages={"r1": 3, "r2": 1})
        out = merge_chunk_responses([a, b], 10)
        assert out["searchIncomplete"] is True and out["narrowingIncomplete"] is True
        assert out["omittedPassages"] == {"r1": 5, "r2": 1}
        assert "searchDegraded" not in out

    def test_cut_short_says_so_even_when_nothing_was_found(self) -> None:
        assert merge_chunk_responses([_nothing()], 10, incomplete=True)["narrowingIncomplete"] is True
        assert merge_chunk_responses([_answer([_hit("p1", 0.5, "r1")])], 10, incomplete=True)["narrowingIncomplete"] is True
        assert "narrowingIncomplete" not in merge_chunk_responses([_answer([_hit("p1", 0.5, "r1")])], 10)

    def test_access_notices_are_joined_without_repeats(self) -> None:
        a = _answer([_hit("p1", 0.5, "r1")], accessNotices=["n1"])
        b = _answer([_hit("p2", 0.4, "r2")], accessNotices=["n1", "n2"])
        assert merge_chunk_responses([a, b], 10)["accessNotices"] == ["n1", "n2"]

    def test_the_inputs_are_not_changed(self) -> None:
        a = _answer([_hit("p1", 0.5, "r1")])
        before = repr(a)
        merge_chunk_responses([a, _answer([_hit("p2", 0.4, "r2")])], 1)
        assert repr(a) == before


def _outage() -> dict:
    """A chunk whose every match storage could not read: the search's own 503."""
    return {
        "searchResults": [], "records": [], "status": Status.STORAGE_UNAVAILABLE.value, "status_code": 503,
        "message": mod.SEARCH_STORAGE_OUTAGE_MESSAGE, "searchIncomplete": mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE,
        "searchDegraded": True, "storageIncomplete": True,
    }


class TestAStorageOutageInOneChunk:
    """A narrowed search merges per chunk: one chunk storage could read nothing of never throws away the readable ones.
    The answer is a 503 only when storage could read nothing in every chunk; otherwise a 200 marked incomplete."""

    def test_the_readable_chunks_are_kept_and_the_answer_says_it_is_incomplete(self) -> None:
        out = merge_chunk_responses([_outage(), _answer([_hit("p2", 0.8, "r2")])], 10)
        assert (out["status"], out["status_code"]) == (OK, 200)
        assert [h["metadata"]["point_id"] for h in out["searchResults"]] == ["p2"]
        assert out["searchIncomplete"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert out["searchDegraded"] is True
        assert out["message"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE

    def test_an_outage_beside_chunks_that_found_nothing_is_an_incomplete_empty_200_never_nothing_matched(self) -> None:
        out = merge_chunk_responses([_nothing(), _outage()], 10)
        assert out["status_code"] == 200 and out["searchResults"] == []
        assert out["searchIncomplete"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert out["message"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert out["storageIncomplete"] is True

    def test_storage_loss_is_read_from_its_flag_never_from_the_wording(self) -> None:
        """Only one ``searchIncomplete`` survives a merge, and a message can be rewritten: storage loss is a flag."""
        index_part = "1 of 3 parts of the search index could not be searched, so this search may have missed documents."
        lost = _answer([_hit("p1", 0.4, "r1")], searchIncomplete=index_part, storageIncomplete=True, message="anything")
        worded = _answer([_hit("p2", 0.8, "r2")], message=mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE)  # the words, no flag
        out = merge_chunk_responses([worded, lost], 10)
        assert out["storageIncomplete"] is True and out["message"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert out["searchIncomplete"] == index_part
        assert not lost_to_storage(worded), "a message that reads like the notice is not storage loss"
        assert lost_to_storage(lost)

    def test_a_chunk_that_lost_some_matches_to_storage_makes_the_merged_message_say_so(self) -> None:
        partial = _answer([_hit("p1", 0.4, "r1")], searchIncomplete=mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE,
                          message=mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE, storageIncomplete=True)
        full = _answer([_hit("p2", 0.8, "r2")], message="Query processed successfully. Relevant records retrieved.")
        out = merge_chunk_responses([full, partial], 10)
        assert out["message"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert out["searchIncomplete"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE

    def test_an_empty_incomplete_answer_drops_the_readable_chunks_no_match_claim(self) -> None:
        """Storage may have hidden matches, so "no relevant documents found" is not known: only the incomplete notice."""
        found_nothing = {**_nothing(), "message": mod.NO_RELEVANT_DOCUMENTS_MESSAGE}
        out = merge_chunk_responses([found_nothing, _outage()], 10)
        assert out["message"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert (out["status"], out["status_code"]) == (Status.EMPTY_RESPONSE.value, 200)

    def test_a_not_found_chunk_beside_an_outage_is_an_empty_incomplete_200_never_a_404(self) -> None:
        not_found = {
            **_nothing(Status.ACCESSIBLE_RECORDS_NOT_FOUND), "status_code": 404,
            "message": mod.ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE,
        }
        out = merge_chunk_responses([not_found, _outage()], 10)
        assert (out["status"], out["status_code"]) == (Status.EMPTY_RESPONSE.value, 200)
        assert out["message"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert out["storageIncomplete"] is True and out["searchResults"] == []

    def test_only_an_outage_in_every_chunk_is_a_503(self) -> None:
        out = merge_chunk_responses([_outage(), _outage()], 10)
        assert (out["status"], out["status_code"]) == (Status.STORAGE_UNAVAILABLE.value, 503)

    @pytest.mark.asyncio
    async def test_a_fused_answer_after_a_chunk_storage_could_read_nothing_of_says_it_is_incomplete(self, service) -> None:
        plan = _narrowing(values=["x"], chunks=[["c1"], ["c2"]])

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            vals = tuple(_narrowing.values) if _narrowing else ("c1",)
            if vals == ("c1",):
                return _outage()
            return _answer([_hit("p2", 0.8, "r2")], message="Query processed successfully. Relevant records retrieved.")

        service._search_with_filters_once = once
        out = await _search(service)
        assert (out["status"], out["status_code"]) == (OK, 200)
        assert [h["metadata"]["point_id"] for h in out["searchResults"]] == ["p2"]
        assert out["searchIncomplete"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert out["message"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE

    @pytest.mark.asyncio
    async def test_a_final_fusing_search_storage_could_read_nothing_of_keeps_the_merged_answer(self, service) -> None:
        plan = _narrowing(values=["x"], chunks=[["c1"], ["c2"]])

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            vals = tuple(_narrowing.values) if _narrowing else ("c1",)
            if vals == ("c1",):
                return _answer([_hit("p1", 0.4, "r1")])
            if vals == ("c2",):
                return _answer([_hit("p2", 0.8, "r2")])
            return _outage()

        service._search_with_filters_once = once
        out = await _search(service)
        assert (out["status"], out["status_code"]) == (OK, 200)
        assert {h["metadata"]["point_id"] for h in out["searchResults"]} == {"p1", "p2"}
        assert out["searchIncomplete"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert out["message"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE


class TestCandidateVirtualIds:
    def test_best_score_first_each_record_once(self) -> None:
        a = _answer([_hit("p1", 0.5, "r1"), _hit("p2", 0.9, "r2")])
        b = _answer([_hit("p3", 0.7, "r1"), _hit("p4", 0.1, "r3")])
        assert candidate_virtual_ids([a, b], 10) == ["v-r2", "v-r1", "v-r3"]

    def test_the_cap_keeps_the_best(self) -> None:
        a = _answer([_hit("p1", 0.5, "r1"), _hit("p2", 0.9, "r2")])
        assert candidate_virtual_ids([a], 1) == ["v-r2"]

    def test_none_when_nothing_was_found(self) -> None:
        assert candidate_virtual_ids([_nothing(), _nothing()], 10) is None

    def test_a_failed_answer_names_no_candidates(self) -> None:
        failed = {"status": Status.ERROR.value, "searchResults": [_hit("p1", 0.5, "r1")]}
        assert candidate_virtual_ids([failed], 10) is None


class TestJoinFlags:
    def test_the_final_answer_gains_the_flags_and_notices_of_the_earlier_one(self) -> None:
        final = _answer([_hit("p1", 0.5, "r1")], accessNotices=["n2"])
        earlier = _answer([], searchIncomplete=True, narrowingIncomplete=True, accessNotices=["n1", "n2"])
        out = join_flags(final, earlier)
        assert out["searchIncomplete"] is True and out["narrowingIncomplete"] is True
        assert out["accessNotices"] == ["n2", "n1"]
        assert out["searchResults"] == final["searchResults"]

    def test_an_earlier_answer_that_lost_matches_to_storage_keeps_saying_so(self) -> None:
        final = _answer([_hit("p1", 0.5, "r1")], message="Query processed successfully. Relevant records retrieved.")
        earlier = _answer([], searchIncomplete=mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE, message=mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE,
                          storageIncomplete=True)
        out = join_flags(final, earlier)
        assert out["message"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert out["searchIncomplete"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert final["message"].startswith("Query processed")

    def test_storage_loss_behind_another_incomplete_notice_keeps_saying_so(self) -> None:
        index_part = "1 of 3 parts of the search index could not be searched, so this search may have missed documents."
        merged = merge_chunk_responses([_answer([_hit("p1", 0.5, "r1")], searchIncomplete=index_part), _outage()], 10)
        assert merged["searchIncomplete"] == index_part
        final = _answer([_hit("p1", 0.5, "r1")], message="Query processed successfully. Relevant records retrieved.")
        assert join_flags(final, merged)["message"] == mod.SEARCH_STORAGE_UNAVAILABLE_MESSAGE

    def test_its_own_flags_win_and_the_inputs_are_not_changed(self) -> None:
        final = _answer([], searchIncomplete="mine")
        before = repr(final)
        assert join_flags(final, _answer([], searchIncomplete="theirs"))["searchIncomplete"] == "mine"
        assert repr(final) == before


@pytest.fixture(autouse=True)
def _a_user_with_a_graph_key(mock_graph_provider) -> Iterator[None]:
    mod._user_cache.clear()
    mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "test@example.com"}
    yield
    mod._user_cache.clear()


@pytest.fixture
def service(logger, mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store) -> Iterator[mod.RetrievalService]:
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder") as cls:
        inst = AsyncMock()
        inst.embed_query = AsyncMock(return_value=MagicMock(indices=[0], values=[1.0]))
        cls.return_value = inst
        registry = MagicMock()
        registry.strategy_name = "single"
        registry.resolve_for_query = AsyncMock(return_value=["test_collection"])
        svc = mod.RetrievalService(
            logger=logger, config_service=mock_config_service, collection_registry=registry,
            vector_db_service=mock_vector_db_service, graph_provider=mock_graph_provider, blob_store=mock_blob_store,
        )
        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=AccessibleContainers(app_ids=frozenset({"a"})))
        svc._execute_parallel_searches = AsyncMock(return_value=[])
        svc._resolve_selection = AsyncMock(return_value=(None, []))
        yield svc


def _search(service: mod.RetrievalService) -> Awaitable[dict]:
    return service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", filter_groups={"projectApps": ["a"]})


def _narrowing(**kw) -> VectorNarrowing:
    return VectorNarrowing(key="virtualRecordId", **kw)


class TestTheDefaultIsOneSearch:
    def test_a_narrowing_has_no_chunks_by_default(self) -> None:
        assert VectorNarrowing().chunks == []
        assert VectorNarrowing(key="k", values=["a"]).chunks == []

    @pytest.mark.asyncio
    async def test_no_hook_answer_is_one_search_and_its_answer_unchanged(self, service) -> None:
        once = AsyncMock(return_value={"status": OK, "searchResults": [], "marker": object()})
        service._search_with_filters_once = once
        out = await _search(service)
        assert once.await_count == 1
        assert out is once.return_value

    @pytest.mark.usefixtures("container_filter_on")
    @pytest.mark.asyncio
    async def test_a_narrowing_without_chunks_runs_the_search_once(self, service) -> None:
        with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=_narrowing(values=["v1", "v2"]))):
            await _search(service)
        assert service._execute_parallel_searches.await_count == 1
        assert service.vector_db_service.filter_collection.await_count == 1
        assert service.vector_db_service.filter_collection.await_args.kwargs["must"]["virtualRecordId"] == ["v1", "v2"]


class TestChunksRunOneSearchEach:
    @pytest.mark.usefixtures("container_filter_on")
    @pytest.mark.asyncio
    async def test_each_chunk_is_a_search_under_the_same_filter_with_its_own_ids(self, service) -> None:
        narrowing = _narrowing(values=["v1", "v2"], chunks=[["v1", "v2"], ["v3"], ["v4", "v5"]])
        with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=narrowing)) as hook:
            await _search(service)
        assert hook.await_count == 1, "the narrowing is built once, not once per chunk"
        calls = service.vector_db_service.filter_collection.await_args_list
        assert [c.kwargs["must"]["virtualRecordId"] for c in calls] == [["v1", "v2"], ["v3"], ["v4", "v5"]]
        assert all(c.kwargs["must"]["orgId"] == "o1" for c in calls)
        assert all(c.kwargs.get("should") == calls[0].kwargs.get("should") for c in calls)

    @pytest.mark.usefixtures("container_filter_on")
    @pytest.mark.asyncio
    async def test_the_first_chunk_is_the_first_search_even_if_values_differ(self, service) -> None:
        narrowing = _narrowing(values=["ignored"], chunks=[["c1"], ["c2"]])
        with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=narrowing)):
            await _search(service)
        calls = service.vector_db_service.filter_collection.await_args_list
        assert [c.kwargs["must"]["virtualRecordId"] for c in calls] == [["c1"], ["c2"]]

    @pytest.mark.asyncio
    async def test_the_chunks_are_fused_by_one_final_search_over_the_records_they_found(self, service) -> None:
        plan = _narrowing(values=["x"], chunks=[["c1"], ["c2"]])
        by_chunk = {
            ("c1",): _answer([_hit("p1", 0.4, "r1")]),
            ("c2",): _answer([_hit("p2", 0.8, "r2")]),
            ("v-r2", "v-r1"): _answer([_hit("pf1", 0.03, "r1"), _hit("pf2", 0.02, "r2")], marker="final"),
        }
        runs = []

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            key = ("c1",) if _narrowing is None else tuple(_narrowing.values)
            runs.append((key, _narrowing.chunks if _narrowing else None))
            return by_chunk[key]

        service._search_with_filters_once = once
        out = await _search(service)
        assert [r[0] for r in runs] == [("c1",), ("c2",), ("v-r2", "v-r1")]
        assert all(r[1] in (None, []) for r in runs)
        assert out["marker"] == "final"
        assert [h["metadata"]["point_id"] for h in out["searchResults"]] == ["pf1", "pf2"], "the final search's own order, not a re-sort by score"

    @pytest.mark.asyncio
    async def test_a_flag_an_earlier_chunk_raised_reaches_the_final_answer(self, service) -> None:
        plan = _narrowing(values=["x"], chunks=[["c1"], ["c2"]])

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            vals = tuple(_narrowing.values) if _narrowing else ("c1",)
            if vals == ("c1",):
                return _answer([_hit("p1", 0.4, "r1")], searchIncomplete=True, accessNotices=["n1"])
            if vals == ("c2",):
                return _answer([_hit("p2", 0.8, "r2")], searchDegraded=True)
            return _answer([_hit("pf", 0.03, "r2")])

        service._search_with_filters_once = once
        out = await _search(service)
        assert [h["metadata"]["point_id"] for h in out["searchResults"]] == ["pf"]
        assert out["searchIncomplete"] is True and out["searchDegraded"] is True
        assert out["accessNotices"] == ["n1"]

    @pytest.mark.asyncio
    async def test_the_caller_and_the_search_options_reach_every_search_the_chunks_make(self, service) -> None:
        plan = _narrowing(values=["x"], chunks=[["c1"], ["c2"]])
        seen = []

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            seen.append((tuple(_narrowing.values) if _narrowing else ("c1",), a, dict(k)))
            vals = seen[-1][0]
            return _answer([_hit(f"p{vals[0]}", 0.5, f"r{vals[0]}")])

        service._search_with_filters_once = once
        await service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", filter_groups={"projectApps": ["a"]}, limit=7,
            virtual_record_ids_from_tool=["v9"], knowledge_search=True, time_range={"from": 1}, caller_user_id="creator-1",
            code_vector_scope="summary",
        )
        assert [v for v, _, _ in seen][:2] == [("c1",), ("c2",)] and len(seen) == 3, "two chunks and the final search"
        for _, a, k in seen:
            assert a == (["q"], "u1", "o1", {"projectApps": ["a"]}, 7, ["v9"])
            assert k == {
                "knowledge_search": True, "time_range": {"from": 1}, "caller_user_id": "creator-1",
                "people_self_user_id": None, "scope_flights": None, "code_vector_scope": "summary",
            }
        # The question a Private-mode search is evidence for reaches every chunk's search and the final one too.
        seen.clear()
        await service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", evidence_for="what changed in May")
        assert len(seen) == 3 and all(k.get("evidence_for") == "what changed in May" for _, _, k in seen)

    @pytest.mark.asyncio
    async def test_a_final_search_that_finds_nothing_keeps_the_merged_answer(self, service) -> None:
        plan = _narrowing(values=["x"], chunks=[["c1"], ["c2"]])

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            vals = tuple(_narrowing.values) if _narrowing else ("c1",)
            if vals == ("c1",):
                return _answer([_hit("p1", 0.4, "r1")])
            if vals == ("c2",):
                return _answer([_hit("p2", 0.8, "r2")])
            return _nothing()

        service._search_with_filters_once = once
        out = await _search(service)
        assert [h["metadata"]["point_id"] for h in out["searchResults"]] == ["p2", "p1"]

    @pytest.mark.asyncio
    async def test_a_failing_final_search_fails_the_answer(self, service) -> None:
        plan = _narrowing(values=["x"], chunks=[["c1"], ["c2"]])
        failed = {"status": Status.ERROR.value, "status_code": 500, "searchResults": []}

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            vals = tuple(_narrowing.values) if _narrowing else ("c1",)
            return _answer([_hit(f"p{vals[0]}", 0.5, f"r{vals[0]}")]) if vals[0] in ("c1", "c2") else failed

        service._search_with_filters_once = once
        assert await _search(service) is failed

    @pytest.mark.asyncio
    async def test_a_failing_chunk_fails_the_answer(self, service) -> None:
        plan = _narrowing(values=["x"], chunks=[["c1"], ["c2"]])
        failed = {"status": Status.ERROR.value, "status_code": 500, "searchResults": []}

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            return _answer([_hit("p1", 0.5, "r1")]) if _narrowing is None else failed

        service._search_with_filters_once = once
        assert await _search(service) is failed

    @pytest.mark.asyncio
    async def test_a_chunk_after_the_deadline_is_skipped_and_the_answer_says_so(self, service) -> None:
        plan = _narrowing(values=["x"], chunks=[["a"], ["b"], ["c"]])
        runs = []

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            runs.append(_narrowing)
            return _answer([_hit("p1", 0.5, "r1")])

        service._search_with_filters_once = once
        with patch.object(mod, "_NARROWING_REQUEST_SECONDS", -1.0):
            out = await _search(service)
        assert len(runs) == 1, "no chunk and no final search once the time is up"
        assert out["narrowingIncomplete"] is True and len(out["searchResults"]) == 1

    @pytest.mark.asyncio
    async def test_a_slow_chunk_is_cut_at_the_deadline(self, service) -> None:
        import asyncio

        plan = _narrowing(values=["x"], chunks=[["a"], ["b"]])
        runs = []

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            runs.append(_narrowing)
            if _narrowing is not None:
                await asyncio.Event().wait()
            return _answer([_hit("p1", 0.5, "r1")])

        service._search_with_filters_once = once
        with patch.object(mod, "_NARROWING_REQUEST_SECONDS", 0.2):
            out = await asyncio.wait_for(_search(service), timeout=10)
        assert out["narrowingIncomplete"] is True and len(out["searchResults"]) == 1
        assert len(runs) == 2, "the slow chunk was started, then cut; no final search"

    @pytest.mark.asyncio
    async def test_a_slow_final_search_is_cut_and_the_merged_answer_is_flagged(self, service) -> None:
        import asyncio

        plan = _narrowing(values=["x"], chunks=[["a"], ["b"]])

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            vals = tuple(_narrowing.values) if _narrowing else ("a",)
            if vals not in (("a",), ("b",)):
                await asyncio.Event().wait()
            return _answer([_hit(f"p{vals[0]}", 0.5, f"r{vals[0]}")])

        service._search_with_filters_once = once
        with patch.object(mod, "_NARROWING_REQUEST_SECONDS", 0.3):
            out = await asyncio.wait_for(_search(service), timeout=10)
        assert out["narrowingIncomplete"] is True and len(out["searchResults"]) == 2

    @pytest.mark.asyncio
    async def test_a_limit_of_none_merges_at_the_default_limit(self, service) -> None:
        plan = _narrowing(values=["x"], chunks=[["a"], ["b"]])
        hits = [_hit(f"p{i}", 1 - i / 100, f"r{i}") for i in range(mod.DEFAULT_SEARCH_LIMIT + 5)]

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            vals = tuple(_narrowing.values) if _narrowing else ("a",)
            if vals == ("a",):
                return _answer(hits[:15])
            if vals == ("b",):
                return _answer(hits[15:])
            return _nothing()

        service._search_with_filters_once = once
        out = await service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", filter_groups={"projectApps": ["a"]}, limit=None)
        assert len(out["searchResults"]) == mod.DEFAULT_SEARCH_LIMIT


class TestReviewFixes:
    def test_the_flag_of_a_chunk_that_found_nothing_is_kept(self) -> None:
        empty = {**_nothing(), "searchIncomplete": True}
        out = merge_chunk_responses([_answer([_hit("p1", 0.5, "r1")]), empty], 10)
        assert out["searchIncomplete"] is True
        assert merge_chunk_responses([_nothing(), empty], 10)["searchIncomplete"] is True

    def test_an_earlier_flag_survives_a_final_search_that_has_none(self) -> None:
        merged = merge_chunk_responses([_answer([_hit("p1", 0.5, "r1")]), {**_nothing(), "searchIncomplete": True}], 10)
        assert join_flags(_answer([_hit("p1", 0.5, "r1")]), merged)["searchIncomplete"] is True

    @pytest.mark.asyncio
    async def test_a_narrowing_on_another_key_is_answered_by_its_chunks_without_a_final_search(self, service) -> None:
        # Fusing by the records the chunks found would drop the narrowing's own condition on its key.
        plan = VectorNarrowing(key="recordGroupIds", values=["x"], chunks=[["g1"], ["g2"]])
        seen = []

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            seen.append(_narrowing)
            return _answer([_hit("p1", 0.5, "r1")]) if _narrowing is None else _answer([_hit("p2", 0.8, "r2")])

        service._search_with_filters_once = once
        out = await _search(service)
        assert len(seen) == 2 and all(n is None or n.key == "recordGroupIds" for n in seen)
        assert [h["metadata"]["point_id"] for h in out["searchResults"]] == ["p2", "p1"]

    @pytest.mark.asyncio
    async def test_a_final_search_that_finds_nothing_keeps_its_flags(self, service) -> None:
        plan = _narrowing(values=["x"], chunks=[["c1"], ["c2"]])

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            vals = tuple(_narrowing.values) if _narrowing else ("c1",)
            if vals in (("c1",), ("c2",)):
                return _answer([_hit(f"p-{vals[0]}", 0.5, f"r-{vals[0]}")])
            return {**_nothing(), "searchIncomplete": True}

        service._search_with_filters_once = once
        out = await _search(service)
        assert out["searchIncomplete"] is True and len(out["searchResults"]) == 2

    @pytest.mark.asyncio
    async def test_a_first_chunk_that_runs_past_the_deadline_is_cut_and_the_answer_says_so(self, service) -> None:
        import asyncio

        plan = _narrowing(values=["x"], chunks=[["a"], ["b"]])

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            if _chunk_sink is not None:
                _chunk_sink["narrowing"] = plan
            await asyncio.Event().wait()
            return _answer([_hit("p1", 0.5, "r1")])

        service._search_with_filters_once = once
        with patch.object(mod, "_NARROWING_REQUEST_SECONDS", 0.2):
            out = await asyncio.wait_for(_search(service), timeout=10)
        assert out["narrowingIncomplete"] is True and out["searchResults"] == []
        assert "in time" in out["message"] and "different keywords" not in out["message"]

    @pytest.mark.asyncio
    async def test_an_unchunked_search_is_not_put_under_the_deadline(self, service) -> None:
        import asyncio

        async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
            await asyncio.sleep(0.4)
            return _answer([_hit("p1", 0.5, "r1")])

        service._search_with_filters_once = once
        with patch.object(mod, "_NARROWING_REQUEST_SECONDS", 0.05):
            out = await _search(service)
        assert "narrowingIncomplete" not in out and len(out["searchResults"]) == 1
