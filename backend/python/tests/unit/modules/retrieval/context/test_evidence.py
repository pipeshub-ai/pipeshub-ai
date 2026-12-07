"""Choosing evidence in a Private mode: only readable passages are scored, the cut keeps the token budget, and a
reranker that fails changes nothing but the order."""

from __future__ import annotations

import asyncio
import logging
import random
from unittest.mock import AsyncMock, patch

import pytest

from app.ai_mode.tokens import estimate_tokens
from app.models.blocks import BlockType
from app.modules.reranker.interface import IReranker, RerankerError, RerankHit
from app.modules.retrieval.context.builder import KnowledgeContextBuilder
from app.modules.retrieval.context.evidence import (
    RENDER_SLACK_TOKENS,
    RERANK_SCORE_KEY,
    EvidencePlan,
    evidence_tokens_of,
    floor_for,
    select_evidence,
)
from app.modules.retrieval.context.neighbours import expand_neighbours
from app.modules.retrieval.context.ranking import rank_units
from app.modules.retrieval.context.renderer import render_knowledge
from app.utils.chat_helpers import CitationRefMapper

_BUILDER = "app.modules.retrieval.context.builder"


def _record(vrid: str, blocks: int = 8) -> dict:
    return {
        "id": f"id-{vrid}",
        "virtual_record_id": vrid,
        "record_name": f"Record {vrid}",
        "context_metadata": f"Record ID: id-{vrid}\nName: Record {vrid}",
        "frontend_url": "https://app.example",
        "block_containers": {
            "blocks": [{"type": BlockType.TEXT.value, "data": f"{vrid} block {i}"} for i in range(blocks)],
            "block_groups": [],
        },
    }


def _unit(vrid: str, index: int, text: str, score: float) -> dict:
    return {
        "virtual_record_id": vrid,
        "block_index": index,
        "block_type": BlockType.TEXT.value,
        "content": text,
        "metadata": {},
        "score": score,
    }


class SpyReranker(IReranker):
    """Scores a passage by how many query words it holds, and keeps every passage it was shown."""

    def __init__(self, *, fail: Exception | None = None, delay: float = 0.0) -> None:
        self.seen: list[str] = []
        self.calls = 0
        self._fail = fail
        self._delay = delay

    @property
    def model_name(self) -> str:
        return "cross-encoder/ettin-reranker-32m-v1"

    async def rerank(self, query: str, documents, top_n=None) -> list[RerankHit]:
        self.calls += 1
        self.seen.extend(documents)
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._fail is not None:
            raise self._fail
        words = set(query.lower().split())
        hits = [RerankHit(i, float(sum(w in doc.lower() for w in words))) for i, doc in enumerate(documents)]
        return sorted(hits, key=lambda h: h.score, reverse=True)


def _plan(**overrides: object) -> EvidencePlan:
    values: dict = {
        "query": "tides moon",
        "language": "en",
        "first_stage": 50,
        "rerank_top_n": 24,
        "keep_max": None,
        "evidence_tokens": 100_000,
        "reranker": None,
        "floor": None,
    }
    values.update(overrides)
    return EvidencePlan(**values)


def _world(readable: int, denied: int) -> tuple[list[dict], dict, dict]:
    """``readable`` passages of readable records and ``denied`` passages of records outside the permission answer;
    the denied ones score highest and mention the query most."""
    units, records, access = [], {}, {}
    for i in range(readable):
        vrid = f"r{i}"
        records[vrid] = _record(vrid)
        access[vrid] = {"_key": f"key-{vrid}"}
        units.append(_unit(vrid, 1, f"readable passage {i} about tides", 0.5 - i / 1000))
    for i in range(denied):
        vrid = f"secret{i}"
        records[vrid] = _record(vrid)
        units.append(_unit(vrid, 1, f"SECRET {i} tides moon tides moon", 0.99))
    return units, records, access


class TestOnlyReadablePassagesAreScored:
    @pytest.mark.asyncio
    async def test_a_passage_outside_the_permission_answer_is_never_shown_to_the_reranker(self, caplog) -> None:
        units, records, access = _world(readable=5, denied=3)
        spy = SpyReranker()
        with caplog.at_level(logging.ERROR):
            chosen = await select_evidence(units, readable=access, records=records, plan=_plan(reranker=spy))

        assert spy.seen and not any("SECRET" in doc for doc in spy.seen)
        assert {u["virtual_record_id"] for u in chosen.units} <= set(access)
        assert chosen.unreadable_dropped == 3
        assert "evidence.unreadable_passage" in caplog.text
        assert "SECRET" not in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("denied", [0, 1, 40])
    async def test_what_is_scored_does_not_depend_on_how_many_passages_were_denied(self, denied) -> None:
        units, records, access = _world(readable=30, denied=denied)
        spy = SpyReranker()
        chosen = await select_evidence(units, readable=access, records=records, plan=_plan(reranker=spy))

        baseline_units, baseline_records, _ = _world(readable=30, denied=0)
        baseline = SpyReranker()
        expected = await select_evidence(
            baseline_units, readable=access, records=baseline_records, plan=_plan(reranker=baseline),
        )
        assert spy.calls == baseline.calls == 1
        assert spy.seen == baseline.seen
        assert [u["virtual_record_id"] for u in chosen.units] == [u["virtual_record_id"] for u in expected.units]

    @pytest.mark.asyncio
    async def test_the_first_stage_counts_readable_passages_only(self) -> None:
        units, records, access = _world(readable=60, denied=40)
        chosen = await select_evidence(units, readable=access, records=records, plan=_plan())
        assert chosen.counts["first_stage"] == 50


class TestRerank:
    @pytest.mark.asyncio
    async def test_english_queries_are_reranked_and_scored(self) -> None:
        records = {v: _record(v) for v in "abc"}
        access = dict.fromkeys(records, {})
        units = [_unit("a", 1, "nothing here", 0.9), _unit("b", 1, "tides and the moon", 0.1), _unit("c", 1, "tides", 0.5)]
        chosen = await select_evidence(units, readable=access, records=records, plan=_plan(reranker=SpyReranker()))
        assert chosen.reranked
        assert [u["virtual_record_id"] for u in chosen.units] == ["b", "c", "a"]
        assert chosen.top_score == 2.0
        assert all(RERANK_SCORE_KEY in u for u in chosen.units)

    @pytest.mark.asyncio
    async def test_the_reranker_scores_the_whole_first_stage_and_the_top_n_are_kept(self) -> None:
        units, records, access = _world(readable=40, denied=0)
        spy = SpyReranker()
        chosen = await select_evidence(units, readable=access, records=records, plan=_plan(reranker=spy, rerank_top_n=16))
        assert len(spy.seen) == 40
        assert len(chosen.units) == 16

    async def test_the_best_passage_below_rank_n_in_the_first_stage_still_reaches_the_model(self) -> None:
        units, records, access = _world(readable=40, denied=0)
        # Retrieval ranks it 35th; it is the only passage that holds both query words.
        units[35] = _unit("r35", 1, "the tides follow the moon", 0.5 - 35 / 1000)
        chosen = await select_evidence(
            units, readable=access, records=records, plan=_plan(reranker=SpyReranker(), rerank_top_n=16),
        )
        assert chosen.units[0]["virtual_record_id"] == "r35"

    async def test_raising_k_past_n_changes_what_is_kept(self) -> None:
        units, records, access = _world(readable=40, denied=0)
        units[30] = _unit("r30", 1, "the tides follow the moon", 0.5 - 30 / 1000)
        kept = {}
        for k in (16, 40):
            chosen = await select_evidence(
                units, readable=access, records=records,
                plan=_plan(reranker=SpyReranker(), rerank_top_n=16, first_stage=k),
            )
            kept[k] = {u["virtual_record_id"] for u in chosen.units}
        assert "r30" not in kept[16] and "r30" in kept[40]

    async def test_the_reranker_is_never_sent_more_passages_than_it_takes(self) -> None:
        from app.modules.reranker.local_model import MAX_RERANK_DOCUMENTS

        units, records, access = _world(readable=100, denied=0)
        spy = SpyReranker()
        await select_evidence(
            units, readable=access, records=records, plan=_plan(reranker=spy, rerank_top_n=16, first_stage=100),
        )
        assert len(spy.seen) == MAX_RERANK_DOCUMENTS

    @pytest.mark.asyncio
    async def test_other_languages_keep_the_retrieval_order(self) -> None:
        units, records, access = _world(readable=5, denied=0)
        spy = SpyReranker()
        chosen = await select_evidence(units, readable=access, records=records, plan=_plan(reranker=spy, language="de"))
        assert spy.calls == 0
        assert not chosen.reranked and chosen.top_score is None
        assert chosen.units == rank_units(units)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "spy", [SpyReranker(fail=RerankerError("down")), SpyReranker(delay=0.2)], ids=["error", "timeout"],
    )
    async def test_a_failed_reranker_keeps_the_retrieval_order_and_gives_no_scores(self, spy) -> None:
        units, records, access = _world(readable=5, denied=0)
        chosen = await select_evidence(
            units, readable=access, records=records,
            plan=_plan(reranker=spy, floor=100.0, rerank_timeout_s=0.05),
        )
        assert not chosen.reranked and chosen.top_score is None and not chosen.all_below_floor
        assert chosen.units == rank_units(units)

    @pytest.mark.asyncio
    async def test_the_floor_drops_weak_passages_but_never_all_of_them(self) -> None:
        records = {v: _record(v) for v in "abc"}
        access = dict.fromkeys(records, {})
        units = [_unit("a", 1, "nothing", 0.9), _unit("b", 1, "tides moon", 0.1), _unit("c", 1, "tides", 0.5)]
        chosen = await select_evidence(units, readable=access, records=records, plan=_plan(reranker=SpyReranker(), floor=1.0))
        assert [u["virtual_record_id"] for u in chosen.units] == ["b", "c"]

        nothing = await select_evidence(units, readable=access, records=records, plan=_plan(reranker=SpyReranker(), floor=9.0))
        assert nothing.all_below_floor
        assert [u["virtual_record_id"] for u in nothing.units] == ["b"]

    @pytest.mark.asyncio
    async def test_keep_max_caps_the_count(self) -> None:
        units, records, access = _world(readable=20, denied=0)
        chosen = await select_evidence(units, readable=access, records=records, plan=_plan(keep_max=8))
        assert len(chosen.units) == 8


class TestTokenBudget:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("seed", range(6))
    async def test_the_kept_evidence_fits_the_budget_however_it_is_numbered(self, seed) -> None:
        rng = random.Random(seed)
        records, units, access = {}, [], {}
        for i in range(30):
            vrid = f"r{i % 9}"
            records[vrid] = _record(vrid, blocks=40)
            access[vrid] = {}
            words = rng.randint(5, 400)
            text = " ".join(rng.choice(["tide", "moon", "Gezeiten", "ज्वार", "ocean", "x" * 12]) for _ in range(words))
            units.append(_unit(vrid, i, text, rng.random()))
        budget = rng.choice([300, 600, 900, 1200])
        chosen = await select_evidence(units, readable=access, records=records, plan=_plan(evidence_tokens=budget))

        assert chosen.units
        assert evidence_tokens_of(chosen.units, records) <= budget - RENDER_SLACK_TOKENS
        # Later in a conversation the citation refs are longer; the slack covers them.
        mapper = CitationRefMapper()
        for n in range(500):
            mapper.get_or_create_ref(f"https://elsewhere/{n}")
        late = render_knowledge(chosen.units, records, ref_mapper=mapper, is_multimodal_llm=False, by_relevance=True)
        assert estimate_tokens(late.text) <= budget

    @pytest.mark.asyncio
    async def test_one_passage_larger_than_the_budget_is_shortened_not_dropped(self) -> None:
        records = {"a": _record("a")}
        units = [_unit("a", 1, "tides " * 3_000, 0.9)]
        chosen = await select_evidence(units, readable={"a": {}}, records=records, plan=_plan(evidence_tokens=400))
        assert len(chosen.units) == 1
        assert 0 < len(chosen.units[0]["content"]) < len(units[0]["content"])
        assert evidence_tokens_of(chosen.units, records) <= 400

    @pytest.mark.asyncio
    async def test_a_large_passage_does_not_push_out_the_smaller_ones_after_it(self) -> None:
        records = {v: _record(v) for v in "abc"}
        access = dict.fromkeys(records, {})
        units = [_unit("a", 1, "small one", 0.9), _unit("b", 1, "big " * 2_000, 0.8), _unit("c", 1, "small two", 0.7)]
        chosen = await select_evidence(units, readable=access, records=records, plan=_plan(evidence_tokens=400))
        assert [u["virtual_record_id"] for u in chosen.units] == ["a", "c"]


def test_the_floors_file_names_the_reranker_it_was_calibrated_for() -> None:
    assert floor_for("en", "cross-encoder/ettin-reranker-32m-v1") is not None
    assert floor_for("en", "some/other-model") is None
    assert floor_for("de", "cross-encoder/ettin-reranker-32m-v1") is None


class TestBuilder:
    def _patches(self, units: list[dict], records: dict) -> tuple:
        async def flatten(search_results, blob_store, org_id, is_multimodal_llm, vr_map, *args, **kwargs) -> list[dict]:
            vr_map.update(records)
            return [dict(u) for u in units]

        return (
            patch(f"{_BUILDER}.get_flattened_results", side_effect=flatten),
            patch(f"{_BUILDER}.enrich_records_with_graph_context", new_callable=AsyncMock),
            patch(f"{_BUILDER}.enrich_virtual_record_id_to_result_with_fk_children", new_callable=AsyncMock),
            patch(f"{_BUILDER}.enrich_records_with_address_links", new_callable=AsyncMock),
        )

    async def _build(self, units, records, access, **kwargs):  # noqa: ANN202
        flatten, graph, fk, links = self._patches(units, records)
        with flatten, graph, fk, links:
            return await KnowledgeContextBuilder(
                blob_store=object(), graph_provider=None, org_id="o1", user_id="u1",
            ).build([], access, is_multimodal_llm=False, **kwargs)

    @pytest.mark.asyncio
    async def test_without_a_plan_the_builder_ranks_and_adds_neighbours_as_before(self) -> None:
        records = {"a": _record("a"), "b": _record("b")}
        units = [_unit("a", 4, "a4", 0.2), _unit("b", 2, "b2", 0.9)]
        knowledge = await self._build(units, records, {}, max_units=4)

        expected = expand_neighbours(rank_units([dict(u) for u in units], 4), records, limit=2)
        assert knowledge.ranked == expected
        assert knowledge.selection is None

    @pytest.mark.asyncio
    async def test_with_a_plan_the_selection_decides_and_no_neighbours_are_added(self) -> None:
        records = {"a": _record("a"), "b": _record("b"), "x": _record("x")}
        access = {"a": {}, "b": {}}
        units = [_unit("a", 4, "a4 tides", 0.2), _unit("b", 2, "b2", 0.9), _unit("x", 1, "x1 tides moon", 0.99)]
        spy = SpyReranker()
        knowledge = await self._build(units, records, access, max_units=4, evidence=_plan(reranker=spy))

        assert [(u["virtual_record_id"], u["block_index"]) for u in knowledge.ranked] == [("a", 4), ("b", 2)]
        assert knowledge.selection is not None and knowledge.selection.unreadable_dropped == 1
        assert not any("x1" in doc for doc in spy.seen)
        assert set(knowledge.virtual_record_id_to_result) == {"a", "b"}


class TestNothingRelevant:
    _TURN = {
        "first_turn": True, "knowledge_only": True, "has_attachments_or_selected_records": False,
        "about_the_conversation": False, "search_complete": True,
    }

    @staticmethod
    def _below():  # noqa: ANN205
        from app.modules.retrieval.context.evidence import SelectedEvidence

        return SelectedEvidence(units=[{}], language="en", reranked=True, top_score=-3.0, all_below_floor=True)

    def test_only_when_every_condition_holds(self) -> None:
        from app.modules.retrieval.context.evidence import (
            TurnFacts,
            is_nothing_relevant,
        )

        assert is_nothing_relevant(self._below(), TurnFacts(**self._TURN))
        for key in self._TURN:
            changed = {**self._TURN, key: not self._TURN[key]}
            assert not is_nothing_relevant(self._below(), TurnFacts(**changed)), key

    def test_without_reranker_scores_or_above_the_floor_it_is_never_not_found(self) -> None:
        from app.modules.retrieval.context.evidence import (
            SelectedEvidence,
            TurnFacts,
            is_nothing_relevant,
        )

        turn = TurnFacts(**self._TURN)
        assert not is_nothing_relevant(None, turn)
        assert not is_nothing_relevant(SelectedEvidence(units=[], language="de"), turn)
        assert not is_nothing_relevant(
            SelectedEvidence(units=[{}], language="en", reranked=True, top_score=5.0, all_below_floor=False), turn,
        )


class TestStageTimings:
    """``evidence.selected`` says where the retrieval time went, as durations and counts only."""

    STAGES = ("query_embed_ms", "first_stage_ms", "permission_check_ms", "rerank_ms", "cut_ms")

    @pytest.mark.asyncio
    async def test_the_line_carries_each_stage_and_no_content(self, caplog) -> None:
        units, records, access = _world(readable=5, denied=0)
        plan = _plan(reranker=SpyReranker())
        plan.timings_ms.update({"query_embed_ms": 11, "first_stage_ms": 22, "permission_check_ms": 33})
        with caplog.at_level(logging.INFO, logger="app.modules.retrieval.context.evidence"):
            await select_evidence(units, readable=access, records=records, plan=plan)
        [line] = [r for r in caplog.records if r.getMessage() == "evidence.selected"]
        fields = {name: getattr(line, name, None) for name in self.STAGES}
        assert fields["query_embed_ms"] == 11 and fields["first_stage_ms"] == 22 and fields["permission_check_ms"] == 33
        assert isinstance(fields["rerank_ms"], int) and isinstance(fields["cut_ms"], int)
        assert "tides" not in caplog.text

    @pytest.mark.asyncio
    async def test_the_search_records_its_stages_on_the_plan(self) -> None:
        from app.modules.retrieval.retrieval_service import _evidence_timed
        from app.utils.stage_timer import span

        plan = _plan()

        class _Service:
            @_evidence_timed
            async def search_with_filters(self, queries, *, evidence_for=None):  # noqa: ANN202
                for name in ("embed", "vector", "access", "access"):
                    with span(name):
                        pass
                return {"evidencePlan": plan}

        await _Service().search_with_filters(["q"], evidence_for="q")
        assert set(plan.timings_ms) == {"query_embed_ms", "first_stage_ms", "permission_check_ms"}
        assert all(isinstance(v, int) and v >= 0 for v in plan.timings_ms.values())
