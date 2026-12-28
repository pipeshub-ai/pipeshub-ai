"""Choosing evidence in a Private mode: only readable passages are scored, the cut keeps the token budget, and a
reranker that fails changes nothing but the order."""

from __future__ import annotations

import asyncio
import logging
import random
from unittest.mock import AsyncMock, patch

import pytest

from app.ai_mode.tokens import estimate_tokens
from app.models.blocks import BlockType, GroupType
from app.modules.reranker.interface import (
    IReranker,
    RerankerError,
    RerankerLoading,
    RerankHit,
)
from app.modules.retrieval.context.builder import KnowledgeContextBuilder
from app.modules.retrieval.context.evidence import (
    RENDER_SLACK_TOKENS,
    RERANK_MS_PER_DOCUMENT,
    RERANK_SCORE_KEY,
    TEXT_CUT_KEY,
    EvidencePlan,
    evidence_tokens_of,
    floor_for,
    rerank_time_budget_s,
    select_evidence,
)
from app.modules.retrieval.context.neighbours import expand_neighbours
from app.modules.retrieval.context.ranking import overlap_scores, rank_units
from app.modules.retrieval.context.renderer import render_knowledge
from app.modules.retrieval.context.units import unit_block_indices
from app.utils.chat_helpers import CitationRefMapper
from tests.support.log_capture import assert_not_logged, failure_line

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

    def __init__(self, *, fail: Exception | None = None, hang: bool = False, hang_after_call: int = 0) -> None:
        self.seen: list[str] = []
        self.batches: list[list[str]] = []
        self.calls = 0
        self._fail = fail
        self._hang = hang
        # Calls up to this one answer at once; later ones never answer until the rerank's wait cancels them (a host
        # that got busy mid-rerank).
        self._hang_after_call = hang_after_call

    @property
    def model_name(self) -> str:
        return "cross-encoder/ettin-reranker-32m-v1"

    async def rerank(self, query: str, documents, top_n=None) -> list[RerankHit]:
        self.calls += 1
        self.seen.extend(documents)
        self.batches.append(list(documents))
        if self._hang and self.calls > self._hang_after_call:
            await asyncio.Event().wait()
        if self._fail is not None:
            raise self._fail
        words = set(query.lower().split())
        hits = [RerankHit(i, float(sum(w in doc.lower() for w in words))) for i, doc in enumerate(documents)]
        return sorted(hits, key=lambda h: h.score, reverse=True)


def ranking_text_of(unit: dict, records: dict) -> str:
    from app.modules.retrieval.context.evidence import ranking_text

    return ranking_text(unit, records)


@pytest.fixture(autouse=True)
def _the_rerank_is_never_late(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rerank's clock stands still, so a stalled runner does not make a reranker that answers at once late. A test of
    the time budget moves its own clock (``_FakeClock``), or hangs until the budget cancels the call."""
    monkeypatch.setattr("app.modules.retrieval.context.evidence._now", lambda: 0.0)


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
        assert_not_logged(caplog.records, "SECRET")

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
        assert spy.calls == baseline.calls
        assert spy.batches == baseline.batches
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
        ("spy", "error_class"),
        [(SpyReranker(fail=RerankerError("down tides")), "internal"), (SpyReranker(hang=True), "timeout")],
        ids=["error", "timeout"],
    )
    async def test_a_failed_reranker_keeps_the_retrieval_order_and_gives_no_scores(self, spy, error_class, caplog) -> None:
        units, records, access = _world(readable=5, denied=0)
        with caplog.at_level(logging.INFO, logger="app.modules.retrieval.context.evidence"):
            chosen = await select_evidence(
                units, readable=access, records=records,
                plan=_plan(reranker=spy, floor=100.0, rerank_timeout_s=0.05),
            )
        assert not chosen.reranked and chosen.top_score is None and not chosen.all_below_floor
        assert chosen.units == rank_units(units)
        # Classed like every other failure; neither the error's text nor a passage is logged.
        failure_line(caplog.records, "evidence.rerank_failed", error_class, logging.WARNING, "tides", "passage")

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
    async def test_one_table_larger_than_the_budget_keeps_the_rows_that_best_match_the_question(self) -> None:
        records = {"a": _record("a")}
        rows = [
            {"content": f"Sensor batch {i}: calibration drift {i}.0 mV, shipped week {i}", "block_type": "table_row",
             "block_index": i, "virtual_record_id": "a"}
            for i in range(300)
        ]
        rows[217]["content"] = "Kelpie K5 tide gauge moon cycle: drift 0.4 mV, shipped week 217"
        table = {"virtual_record_id": "a", "block_index": 0, "block_type": "table", "metadata": {}, "score": 0.9,
                 "content": ("Calibration log", rows)}
        chosen = await select_evidence([table], readable={"a": {}}, records=records, plan=_plan(evidence_tokens=400))
        [kept] = chosen.units
        kept_rows = kept["content"][1]
        assert 0 < len(kept_rows) < len(rows) and rows[217] in kept_rows
        assert [r["block_index"] for r in kept_rows] == sorted(r["block_index"] for r in kept_rows)
        assert evidence_tokens_of(chosen.units, records) <= 400

    @pytest.mark.asyncio
    async def test_a_cut_group_names_a_shown_block_as_its_own_and_its_hit(self) -> None:
        # The search matched block 0, which the cut drops: the unit's link, hit and recorded blocks must not name it.
        records = {"a": _record("a")}
        rows = [{"content": f"Moon phase note {i} for the harbour log", "block_type": "text",
                 "block_index": i, "virtual_record_id": "a", "metadata": {"blockNum": [i + 1]}} for i in range(200)]
        rows[0]["content"] = "Harbour log, kept by the harbour master"
        rows[150]["content"] = "Moon tides table: spring tide 4.2 m"
        group = {"virtual_record_id": "a", "block_index": 0, "block_type": "text_section", "score": 0.9,
                 "metadata": {"blockNum": [1]}, "hit_block_scores": {0: 0.9}, "content": ("", rows)}
        chosen = await select_evidence([group], readable={"a": {}}, records=records, plan=_plan(evidence_tokens=120))
        [kept] = chosen.units
        shown = [r["block_index"] for r in kept["content"][1]]
        assert 0 not in shown and kept["block_index"] == 150 and kept["metadata"] == {"blockNum": [151]}
        assert set(kept["hit_block_scores"]) <= set(shown) and kept["hit_block_scores"]
        assert set(unit_block_indices(kept)) == set(shown)

    @pytest.mark.asyncio
    async def test_a_group_whose_only_block_is_too_large_is_shortened_not_dropped(self) -> None:
        # A blockquote of one long paragraph: no whole block fits, so the block is cut, keeping its identity.
        records = {"a": _record("a")}
        text = " ".join(f"Entry {i}: spring tide {i % 7}.{i % 10} m at berth {i * 13 % 97}." for i in range(400))
        quote = {"content": text, "block_type": "text",
                 "block_index": 7, "virtual_record_id": "a", "metadata": {"blockNum": [8]}}
        group = {"virtual_record_id": "a", "block_index": 7, "block_type": "text_section", "score": 0.9,
                 "metadata": {"blockNum": [8]}, "hit_block_scores": {7: 0.9}, "content": ("", [quote])}
        chosen = await select_evidence([group], readable={"a": {}}, records=records, plan=_plan(evidence_tokens=300))
        [kept] = chosen.units
        [shown] = kept["content"][1]
        assert shown["block_index"] == 7 and kept["block_index"] == 7 and kept["metadata"] == {"blockNum": [8]}
        assert 0 < len(shown["content"]) < len(quote["content"]) and quote["content"].startswith(shown["content"])
        assert kept["hit_block_scores"] == {7: 0.9}
        assert evidence_tokens_of(chosen.units, records) <= 300
        assert kept[TEXT_CUT_KEY] is True, "its block was cut: coverage must not count it as shown whole"

    @pytest.mark.asyncio
    async def test_a_tables_summary_too_large_for_the_room_is_shortened_beside_its_matched_row(self) -> None:
        # A wide table's summary holds its full column list: alone it fills the room, so it gives way to the row.
        records = {"a": _record("a")}
        ddl = "CREATE TABLE tides (" + ", ".join(f"column_{i} VARCHAR(64)" for i in range(400)) + ")"
        row = {"content": "Berth 7: spring tide 4.2 m on 12 March.", "block_type": "table_row", "block_index": 3,
               "virtual_record_id": "a", "metadata": {"blockNum": [4]}}
        table = {"virtual_record_id": "a", "block_index": 3, "block_type": GroupType.TABLE.value, "score": 0.9,
                 "metadata": {"blockNum": [4]}, "hit_block_scores": {3: 0.9}, "content": (ddl, [row])}
        chosen = await select_evidence([table], readable={"a": {}}, records=records, plan=_plan(evidence_tokens=300))
        [kept] = chosen.units
        summary, [shown] = kept["content"]
        assert shown == row, "the matched row shows whole"
        assert 0 < len(summary) < len(ddl) and ddl.startswith(summary)
        assert evidence_tokens_of(chosen.units, records) <= 300

    @pytest.mark.asyncio
    async def test_a_long_summary_and_a_long_row_are_both_shortened_rather_than_dropped(self) -> None:
        records = {"a": _record("a")}
        ddl = "CREATE TABLE tides (" + ", ".join(f"column_{i} VARCHAR(64)" for i in range(400)) + ")"
        long_row = " ".join(f"Berth {i}: spring tide {i % 9}.{i % 7} m." for i in range(400))
        row = {"content": long_row, "block_type": "table_row", "block_index": 3, "virtual_record_id": "a",
               "metadata": {"blockNum": [4]}}
        table = {"virtual_record_id": "a", "block_index": 3, "block_type": GroupType.TABLE.value, "score": 0.9,
                 "metadata": {"blockNum": [4]}, "hit_block_scores": {3: 0.9}, "content": (ddl, [row])}
        chosen = await select_evidence([table], readable={"a": {}}, records=records, plan=_plan(evidence_tokens=300))
        [kept] = chosen.units
        summary, [shown] = kept["content"]
        assert shown["block_index"] == 3 and kept["block_index"] == 3 and kept["metadata"] == {"blockNum": [4]}
        assert 0 < len(shown["content"]) < len(long_row) and long_row.startswith(shown["content"])
        assert len(summary) < len(ddl) and ddl.startswith(summary)
        assert evidence_tokens_of(chosen.units, records) <= 300
        assert kept[TEXT_CUT_KEY] is True

    @pytest.mark.asyncio
    async def test_a_passage_that_fits_whole_carries_no_cut_mark(self) -> None:
        records = {"a": _record("a")}
        chosen = await select_evidence([_unit("a", 1, "Spring tides peak at 4.2 m.", 0.9)], readable={"a": {}},
                                       records=records, plan=_plan(evidence_tokens=300))
        assert TEXT_CUT_KEY not in chosen.units[0]

    @pytest.mark.asyncio
    async def test_a_cut_prefers_a_search_hit_among_blocks_that_match_alike(self) -> None:
        records = {"a": _record("a")}
        rows = [{"content": f"Moon tides line {i}", "block_type": "text", "block_index": i, "virtual_record_id": "a"}
                for i in range(200)]
        group = {"virtual_record_id": "a", "block_index": 0, "block_type": "text_section", "score": 0.9,
                 "metadata": {}, "hit_block_scores": {120: 0.9}, "content": ("", rows)}
        chosen = await select_evidence([group], readable={"a": {}}, records=records, plan=_plan(evidence_tokens=120))
        assert 120 in [r["block_index"] for r in chosen.units[0]["content"][1]]

    @pytest.mark.asyncio
    async def test_one_table_larger_than_the_budget_keeps_its_shape_and_the_rows_that_fit(self) -> None:
        records = {"a": _record("a")}
        rows = [{**_unit("a", i, f"row {i} " + "tides " * 60, 0.9), "metadata": {"blockNum": [i]}} for i in range(40)]
        table = {**_unit("a", 0, "", 0.9), "block_type": GroupType.TABLE.value, "content": ("Tide table", rows)}
        chosen = await select_evidence([table], readable={"a": {}}, records=records, plan=_plan(evidence_tokens=600))

        assert len(chosen.units) == 1
        summary, kept_rows = chosen.units[0]["content"]
        assert summary == "Tide table"
        assert 0 < len(kept_rows) < len(rows)
        assert kept_rows == rows[: len(kept_rows)]
        # A cut table names a block it shows as its own (its link and citations): here the first row.
        assert chosen.units[0]["metadata"] == rows[0]["metadata"]
        assert evidence_tokens_of(chosen.units, records) <= 600

    @pytest.mark.asyncio
    async def test_one_list_item_larger_than_the_budget_is_shortened_in_place(self) -> None:
        records = {"a": _record("a")}
        item = _unit("a", 3, "tides " * 3_000, 0.9)
        group = {**_unit("a", 3, "", 0.9), "block_type": GroupType.LIST.value, "content": ("", [item])}
        chosen = await select_evidence([group], readable={"a": {}}, records=records, plan=_plan(evidence_tokens=400))

        assert len(chosen.units) == 1
        summary, children = chosen.units[0]["content"]
        assert summary == "" and len(children) == 1
        assert 0 < len(children[0]["content"]) < len(item["content"])
        assert children[0]["block_index"] == 3
        assert evidence_tokens_of(chosen.units, records) <= 400

    @pytest.mark.asyncio
    async def test_a_long_list_over_the_budget_keeps_the_matched_item_and_its_neighbours_in_order(self) -> None:
        records = {"a": _record("a", blocks=40)}
        items = [_unit("a", i, f"item {i} " + "tides " * 60, 0.9) for i in range(40)]
        group = {**_unit("a", 0, "", 0.9), "block_type": GroupType.LIST.value, "content": ("", items),
                 "hit_block_scores": {39: 0.9}}
        chosen = await select_evidence([group], readable={"a": {}}, records=records, plan=_plan(evidence_tokens=600))

        assert len(chosen.units) == 1
        _, kept = chosen.units[0]["content"]
        indices = [child["block_index"] for child in kept]
        assert 39 in indices and 0 < len(indices) < len(items)
        assert indices == list(range(40 - len(indices), 40)), "the nearest items, in document order"
        assert evidence_tokens_of(chosen.units, records) <= 600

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


    @pytest.mark.asyncio
    async def test_what_enrichment_adds_is_cut_to_the_budget_too(self) -> None:
        records = {v: _record(v) for v in "ab"}
        access = dict.fromkeys(records, {})
        units = [_unit("a", 1, "tides " * 150, 0.9), _unit("b", 1, "moon " * 150, 0.8)]
        budget = 500

        async def add_fk_table(records_map, *args, **kwargs) -> None:
            ranked = args[3]
            records_map["fk"] = _record("fk")
            ranked.append({**_unit("fk", 0, "", 0.0), "block_type": GroupType.TABLE.value,
                           "content": ("DDL:\n" + "column int,\n" * 400, [])})
            records_map["a"]["context_metadata"] += "\nRelated: " + "linked record " * 100

        flatten, graph, _fk, links = self._patches(units, records)
        with flatten, graph, links, patch(
            f"{_BUILDER}.enrich_virtual_record_id_to_result_with_fk_children", side_effect=add_fk_table,
        ):
            knowledge = await KnowledgeContextBuilder(
                blob_store=object(), graph_provider=None, org_id="o1", user_id="u1",
            ).build([], access, is_multimodal_llm=False, include_fk_children=True,
                    evidence=_plan(evidence_tokens=budget))

        shown = knowledge.virtual_record_id_to_result
        assert knowledge.ranked
        assert evidence_tokens_of(knowledge.ranked, shown) <= budget
        assert set(shown) == {unit["virtual_record_id"] for unit in knowledge.ranked}
        assert knowledge.selection is not None
        assert knowledge.selection.units == knowledge.ranked
        assert knowledge.selection.counts["kept"] == len(knowledge.ranked)


    @pytest.mark.asyncio
    async def test_a_header_of_related_records_over_the_budget_is_trimmed_before_the_only_hit(self) -> None:
        records = {"a": _record("a")}
        units = [_unit("a", 1, "the tides follow the moon", 0.9)]
        related = [{"record_id": f"rel-{i}", "record_name": f"Related record {i} " + "name " * 20, "labels": ["CHILD"]}
                   for i in range(50)]
        links = {"mentioned_in": [{"record_id": f"m-{i}", "record_name": f"Mention {i}"} for i in range(5)]}

        async def relate(records_map, *args, **kwargs) -> None:
            records_map["a"]["node_relations"] = related
            records_map["a"]["address_links"] = links

        flatten, graph, _fk, links_patch = self._patches(units, records)
        with flatten, graph, links_patch, patch(
            f"{_BUILDER}.enrich_virtual_record_id_to_result_with_fk_children", side_effect=relate,
        ):
            knowledge = await KnowledgeContextBuilder(
                blob_store=object(), graph_provider=None, org_id="o1", user_id="u1",
            ).build([], {"a": {}}, is_multimodal_llm=False, include_fk_children=True, evidence=_plan(evidence_tokens=1_200))

        assert [u["content"] for u in knowledge.ranked] == ["the tides follow the moon"]
        shown = knowledge.virtual_record_id_to_result
        assert not shown["a"]["node_relations"] and not shown["a"]["address_links"]
        assert evidence_tokens_of(knowledge.ranked, shown) <= 1_200


def test_related_records_go_before_the_only_passage_is_shortened() -> None:
    """A header that leaves room for only part of the passage loses its optional related records first."""
    from app.modules.retrieval.context.evidence import SelectedEvidence, fit_to_budget

    unit = _unit("a", 1, "the tides follow the moon " * 60, 0.9)
    bare = {"a": _record("a")}
    budget = evidence_tokens_of([unit], bare) + RENDER_SLACK_TOKENS  # the whole passage fits without the relations
    related = [{"record_id": f"rel-{i}", "record_name": f"Related {i}", "labels": ["CHILD"]} for i in range(8)]
    records = {"a": {**_record("a"), "node_relations": related}}
    assert evidence_tokens_of([unit], records) > budget - RENDER_SLACK_TOKENS  # with them it does not

    kept = fit_to_budget(SelectedEvidence(units=[unit], language="en"), records, budget)

    assert [u["content"] for u in kept] == [unit["content"]]
    assert not records["a"]["node_relations"]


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


class TestRerankOnABusyHost:
    """The rerank's time budget follows how many passages it scores and stops at the ceiling; passages are scored
    best first stage first, N per call, so a slow host still orders the ones most likely kept; every timeout and
    fallback is counted on the INFO line."""

    def test_the_time_budget_grows_with_the_passages_and_stops_at_the_ceiling(self) -> None:
        assert rerank_time_budget_s(16, ceiling_s=10) < rerank_time_budget_s(32, ceiling_s=10) < rerank_time_budget_s(50, ceiling_s=10)
        # Never under what an unloaded run of that many passages takes.
        assert rerank_time_budget_s(50, ceiling_s=10) > 50 * RERANK_MS_PER_DOCUMENT / 1000
        assert rerank_time_budget_s(64, ceiling_s=1.0) == 1.0

    @pytest.mark.asyncio
    async def test_passages_are_scored_n_per_call_in_first_stage_order(self) -> None:
        units, records, access = _world(readable=40, denied=0)
        spy = SpyReranker()
        chosen = await select_evidence(units, readable=access, records=records, plan=_plan(reranker=spy, rerank_top_n=16))
        assert [len(batch) for batch in spy.batches] == [16, 16, 8]
        first_stage = [ranking_text_of(u, records) for u in rank_units(units)]
        assert [doc for batch in spy.batches for doc in batch] == first_stage
        assert chosen.reranked and len(chosen.units) == 16

    @pytest.mark.asyncio
    async def test_no_call_of_a_split_rerank_sees_a_passage_outside_the_permission_answer(self) -> None:
        units, records, access = _world(readable=40, denied=20)
        spy = SpyReranker()
        await select_evidence(units, readable=access, records=records, plan=_plan(reranker=spy, rerank_top_n=16))
        assert len(spy.batches) == 3 and not any("SECRET" in doc for batch in spy.batches for doc in batch)

    @pytest.mark.asyncio
    async def test_a_slow_reranker_keeps_the_order_of_what_it_scored_in_time(self) -> None:
        units, records, access = _world(readable=40, denied=0)
        units[5] = _unit("r5", 1, "the tides follow the moon", 0.5 - 5 / 1000)
        units[30] = _unit("r30", 1, "tides moon tides moon", 0.5 - 30 / 1000)
        spy = SpyReranker(hang=True, hang_after_call=1)
        chosen = await select_evidence(
            units, readable=access, records=records,
            plan=_plan(reranker=spy, rerank_top_n=16, floor=100.0, rerank_timeout_s=0.2),
        )
        # The first call (first-stage top 16) came back: its best passage leads, though retrieval ranked it 6th.
        assert chosen.units[0]["virtual_record_id"] == "r5"
        assert len(chosen.units) == 16
        assert "r30" not in {u["virtual_record_id"] for u in chosen.units}
        # Not every passage was scored: no floor, no "nothing relevant", no top score.
        assert not chosen.reranked and chosen.top_score is None and not chosen.all_below_floor
        assert chosen.rerank == {"documents": 40, "scored": 16, "unscored": 24, "timeouts": 1, "errors": 0, "loading": 0}

    def test_the_cpu_budget_is_the_measured_cost_three_times_over_capped_at_two_and_a_half_seconds(self) -> None:
        # 0.25 s per call plus 18 ms a passage, three times over; a 49-passage first stage reaches the 2.5 s ceiling.
        assert rerank_time_budget_s(16, ceiling_s=10) == pytest.approx(0.25 + 16 * 0.018 * 3)
        assert rerank_time_budget_s(40, ceiling_s=10) == pytest.approx(0.25 + 40 * 0.018 * 3)
        assert rerank_time_budget_s(49, ceiling_s=2.5) == 2.5
        assert rerank_time_budget_s(40, ceiling_s=2.5) < 2.5

    @pytest.mark.asyncio
    async def test_a_partial_rerank_puts_the_unscored_passages_after_the_scored_in_retrieval_order(self) -> None:
        """A reranker that scored only some passages before time ran out: the rest still reach the model, after the
        scored ones, in the order retrieval gave them."""

        class ScoresAFew(SpyReranker):
            async def rerank(self, query: str, documents, top_n=None) -> list[RerankHit]:
                hits = await super().rerank(query, documents, top_n)
                return [hit for hit in hits if hit.index in (2, 0)]  # what came back before the deadline

        units, records, access = _world(readable=40, denied=0)
        spy = ScoresAFew(hang=True, hang_after_call=1)
        chosen = await select_evidence(
            units, readable=access, records=records,
            plan=_plan(reranker=spy, rerank_top_n=16, rerank_timeout_s=0.2),
        )

        first_stage = [u["virtual_record_id"] for u in rank_units(units)]
        scored = {first_stage[0], first_stage[2]}
        got = [u["virtual_record_id"] for u in chosen.units]
        assert len(got) == 16
        assert set(got[:2]) == scored
        assert got[2:] == [vrid for vrid in first_stage if vrid not in scored][:14]
        assert chosen.rerank["scored"] == 2 and not chosen.reranked

    @pytest.mark.asyncio
    async def test_a_hit_outside_its_call_is_ignored_not_given_to_a_passage_of_a_later_call(self) -> None:
        class StrayIndex(SpyReranker):
            async def rerank(self, query: str, documents, top_n=None) -> list[RerankHit]:
                hits = await super().rerank(query, documents, top_n)
                # A first-call hit numbered past the call: it must not land on passage 16 + 3 of the next call.
                return [*hits, RerankHit(len(documents) + 3, 1_000.0)] if self.calls == 1 else hits

        units, records, access = _world(readable=40, denied=0)
        chosen = await select_evidence(
            units, readable=access, records=records, plan=_plan(reranker=StrayIndex(), rerank_top_n=16),
        )

        assert chosen.reranked
        assert chosen.top_score < 1_000.0
        assert all(u[RERANK_SCORE_KEY] < 1_000.0 for u in chosen.units)

    @pytest.mark.asyncio
    async def test_a_reranker_still_loading_is_skipped_with_its_reason_and_counted(self, caplog) -> None:
        units, records, access = _world(readable=5, denied=0)
        spy = SpyReranker(fail=RerankerLoading("the reranker is loading"))
        with caplog.at_level(logging.INFO, logger="app.modules.retrieval.context.evidence"):
            chosen = await select_evidence(
                units, readable=access, records=records, plan=_plan(reranker=spy, floor=100.0, rerank_timeout_s=0.2),
            )
        assert spy.calls == 1
        assert chosen.units == rank_units(units)
        assert not chosen.reranked and chosen.top_score is None and not chosen.all_below_floor
        assert chosen.rerank == {"documents": 5, "scored": 0, "unscored": 5, "timeouts": 0, "errors": 0, "loading": 1}
        [skipped] = [r for r in caplog.records if r.getMessage() == "evidence.rerank_skipped"]
        assert skipped.reason == "reranker_loading" and skipped.levelno == logging.WARNING
        assert not [r for r in caplog.records if r.getMessage() == "evidence.rerank_failed"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("spy", "expected"),
        [
            (SpyReranker(), {"documents": 40, "scored": 40, "unscored": 0, "timeouts": 0, "errors": 0}),
            (SpyReranker(hang=True, hang_after_call=2), {"documents": 40, "scored": 32, "unscored": 8, "timeouts": 1, "errors": 0}),
            (SpyReranker(hang=True), {"documents": 40, "scored": 0, "unscored": 40, "timeouts": 1, "errors": 0}),
            (SpyReranker(fail=RerankerError("down")), {"documents": 40, "scored": 0, "unscored": 40, "timeouts": 0, "errors": 1}),
        ],
        ids=["complete", "partial", "timeout", "error"],
    )
    async def test_every_timeout_and_fallback_is_counted_on_the_info_line(self, caplog, spy, expected) -> None:
        units, records, access = _world(readable=40, denied=0)
        with caplog.at_level(logging.INFO, logger="app.modules.retrieval.context.evidence"):
            await select_evidence(
                units, readable=access, records=records, plan=_plan(reranker=spy, rerank_top_n=16, rerank_timeout_s=0.2),
            )
        [line] = [r for r in caplog.records if r.getMessage() == "evidence.selected"]
        assert line.levelno == logging.INFO
        assert {key: getattr(line, f"rerank_{key}") for key in expected} == expected
        assert_not_logged(caplog.records, "tides", "passage")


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
        assert_not_logged(caplog.records, "tides")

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


class _FakeClock:
    """The rerank's clock (``evidence._now``), moved only by the reranker below."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class _TimedReranker(SpyReranker):
    """Answers at once on the wall clock; each call costs ``cost`` seconds on the fake clock."""

    def __init__(self, clock: _FakeClock, cost: float) -> None:
        super().__init__()
        self._clock = clock
        self._cost = cost

    async def rerank(self, query: str, documents, top_n=None) -> list[RerankHit]:
        hits = await super().rerank(query, documents, top_n)
        self._clock.now += self._cost
        return hits


class TestRerankTimeBudgetOnAFakeClock:
    """The rerank's time budget on a clock only the reranker moves: the same answer on a busy runner and an idle one,
    with no wall-clock wait. The real models' absolute latency is measured apart, as advice (local-cpu-models.yml)."""

    @pytest.fixture
    def clock(self, monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
        from app.modules.retrieval.context import evidence

        clock = _FakeClock()
        monkeypatch.setattr(evidence, "_now", clock)
        return clock

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("cost", "calls", "scored"), [(0.3, 3, 40), (0.6, 2, 16), (1.2, 1, 0)])
    async def test_the_rerank_stops_at_its_time_budget(self, clock: _FakeClock, cost: float, calls: int, scored: int) -> None:
        # 40 passages, 16 a call, a 1.0 s budget: a call that ends past the budget counts as late, and none starts after it.
        units, records, access = _world(readable=40, denied=0)
        spy = _TimedReranker(clock, cost)
        chosen = await select_evidence(
            units, readable=access, records=records, plan=_plan(reranker=spy, rerank_top_n=16, rerank_timeout_s=1.0),
        )
        assert spy.calls == calls
        assert (chosen.rerank["scored"], chosen.rerank["unscored"]) == (scored, 40 - scored)
        assert chosen.rerank["timeouts"] == (0 if scored == 40 else 1)
        assert chosen.reranked is (scored == 40)

    @pytest.mark.asyncio
    async def test_a_partial_rerank_keeps_the_scored_order_and_puts_the_unscored_after_it(self, clock: _FakeClock) -> None:
        from app.modules.retrieval.context import evidence

        units, records, _ = _world(readable=40, denied=0)
        units[9] = _unit("r9", 1, "the tides follow the moon", 0.5 - 9 / 1000)  # the first call's best passage
        candidates = rank_units(units)
        first_stage = [u["virtual_record_id"] for u in candidates]
        outcome: dict[str, int] = {}
        ranked, complete = await evidence._rerank(
            _plan(reranker=_TimedReranker(clock, 0.6), rerank_top_n=16, rerank_timeout_s=1.0), candidates, records, outcome,
        )
        ids = [u["virtual_record_id"] for u in ranked]
        assert not complete and outcome["scored"] == 16
        assert ids[:16] == ["r9", *(v for v in first_stage[:16] if v != "r9")]  # scored: best first, ties in order
        assert ids[16:] == first_stage[16:]  # unscored: after them, in retrieval order
        assert all(RERANK_SCORE_KEY in u for u in ranked[:16]) and not any(RERANK_SCORE_KEY in u for u in ranked[16:])

    @pytest.mark.asyncio
    async def test_every_first_stage_passage_up_to_the_cap_is_offered_in_order(self, clock: _FakeClock) -> None:
        from app.modules.reranker.local_model import MAX_RERANK_DOCUMENTS

        size = MAX_RERANK_DOCUMENTS + 20
        units, records, access = _world(readable=size, denied=0)
        spy = _TimedReranker(clock, 0.0)
        await select_evidence(
            units, readable=access, records=records, plan=_plan(reranker=spy, rerank_top_n=16, first_stage=size),
        )
        assert spy.seen == [ranking_text_of(u, records) for u in rank_units(units)][:MAX_RERANK_DOCUMENTS]


def _hosted(limit: int, **overrides: object) -> EvidencePlan:
    """The standard mode's plan, as ``evidence_plan_for`` builds it for a caller that asked for ``limit`` results."""
    return _plan(
        first_stage=max(50, limit), rerank_top_n=None, keep_max=limit, evidence_tokens=None, hosted=True, **overrides,
    )


class TestHostedRerank:
    """The standard mode's optional rerank changes the order and nothing else: any language, one call, the caller's
    count, and the retrieval order whenever the service does not answer in time."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("language", ["en", "de", "und"])
    async def test_the_first_stage_is_scored_in_one_call_in_any_language_and_the_callers_count_is_kept(self, language) -> None:
        units, records, access = _world(readable=40, denied=0)
        # Retrieval ranks it 35th, outside the 10 the caller asked for; it is the only passage with both query words.
        units[35] = _unit("r35", 1, "the tides follow the moon", 0.5 - 35 / 1000)
        spy = SpyReranker()
        chosen = await select_evidence(
            units, readable=access, records=records, plan=_hosted(10, reranker=spy, language=language),
        )
        assert [len(batch) for batch in spy.batches] == [40]
        assert chosen.reranked and len(chosen.units) == 10
        assert chosen.units[0]["virtual_record_id"] == "r35"
        # The rest tie on the reranker's score, so they keep the order retrieval gave them.
        assert chosen.units[1:] == [{**u, RERANK_SCORE_KEY: 1.0} for u in rank_units(units)[:9]]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("spy", "counted"),
        [(SpyReranker(fail=RerankerError("down tides")), "errors"), (SpyReranker(hang=True), "timeouts")],
        ids=["error", "timeout"],
    )
    async def test_a_reranker_that_fails_or_is_late_keeps_the_retrieval_order_and_the_count(self, spy, counted, caplog) -> None:
        units, records, access = _world(readable=40, denied=0)
        with caplog.at_level(logging.INFO, logger="app.modules.retrieval.context.evidence"):
            chosen = await select_evidence(
                units, readable=access, records=records, plan=_hosted(10, reranker=spy, rerank_timeout_s=0.05),
            )
        assert chosen.units == rank_units(units, 10)
        assert not chosen.reranked and chosen.top_score is None
        [line] = [r for r in caplog.records if r.getMessage() == "evidence.selected"]
        assert (line.rerank_documents, line.rerank_scored, getattr(line, f"rerank_{counted}")) == (40, 0, 1)
        assert isinstance(line.rerank_ms, int) and line.units_kept == 10
        assert_not_logged(caplog.records, "tides", "passage")

    @pytest.mark.asyncio
    async def test_no_passage_is_dropped_for_its_score_and_not_found_is_never_read_from_it(self) -> None:
        from app.modules.retrieval.context.evidence import (
            TurnFacts,
            is_nothing_relevant,
        )

        units, records, access = _world(readable=12, denied=0)
        # Nothing matches the query: a local mode's floor would call this "nothing relevant".
        chosen = await select_evidence(
            units, readable=access, records=records, plan=_hosted(12, reranker=SpyReranker(), query="zebra"),
        )
        assert chosen.reranked and chosen.top_score == 0.0
        assert len(chosen.units) == 12 and chosen.evidence_tokens is None
        assert not chosen.all_below_floor
        assert not is_nothing_relevant(chosen, TurnFacts(**TestNothingRelevant._TURN))

    @pytest.mark.asyncio
    async def test_passages_past_what_one_call_takes_follow_the_scored_ones_in_retrieval_order(self) -> None:
        from app.modules.reranker.local_model import MAX_RERANK_DOCUMENTS

        units, records, access = _world(readable=100, denied=0)
        units[60] = _unit("r60", 1, "the tides follow the moon", 0.5 - 60 / 1000)
        spy = SpyReranker()
        chosen = await select_evidence(units, readable=access, records=records, plan=_hosted(100, reranker=spy))
        first_stage = rank_units(units)
        assert [len(batch) for batch in spy.batches] == [MAX_RERANK_DOCUMENTS]
        assert len(chosen.units) == 100 and chosen.units[0]["virtual_record_id"] == "r60"
        assert chosen.units[MAX_RERANK_DOCUMENTS:] == first_stage[MAX_RERANK_DOCUMENTS:]

    @pytest.mark.asyncio
    async def test_a_passage_outside_the_permission_answer_is_never_sent_to_the_service(self) -> None:
        units, records, access = _world(readable=5, denied=3)
        spy = SpyReranker()
        chosen = await select_evidence(units, readable=access, records=records, plan=_hosted(10, reranker=spy))
        assert len(spy.seen) == 5 and not any("SECRET" in doc for doc in spy.seen)
        assert chosen.unreadable_dropped == 3 and len(chosen.units) == 5

    @pytest.mark.asyncio
    async def test_a_few_passages_get_the_whole_ceiling_not_the_local_models_per_passage_budget(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.modules.retrieval.context import evidence

        clock = _FakeClock()
        monkeypatch.setattr(evidence, "_now", clock)
        units, records, access = _world(readable=3, denied=0)
        cost = 1.0
        assert rerank_time_budget_s(3, ceiling_s=1.8) < cost
        local = await select_evidence(
            units, readable=access, records=records, plan=_plan(reranker=_TimedReranker(clock, cost), rerank_timeout_s=1.8),
        )
        hosted = await select_evidence(
            units, readable=access, records=records,
            plan=_hosted(3, reranker=_TimedReranker(clock, cost), rerank_timeout_s=1.8),
        )
        assert not local.reranked and hosted.reranked

    @pytest.mark.asyncio
    async def test_the_builder_keeps_the_callers_count_and_adds_neighbours_as_without_a_plan(self) -> None:
        records = {v: _record(v) for v in "abc"}
        access = dict.fromkeys(records, {})
        units = [_unit("a", 4, "a4", 0.9), _unit("b", 2, "b2 tides", 0.5), _unit("c", 6, "c6 tides moon", 0.1)]
        build = TestBuilder()._build

        plain = await build(units, records, access, max_units=3)
        knowledge = await build(units, records, access, max_units=3, evidence=_hosted(2, reranker=SpyReranker()))
        # ``max_units`` is the builder's caller's count; the plan's own (one search's limit) gives way to it.
        hits = [u for u in knowledge.ranked if "score" in u]
        assert [u["virtual_record_id"] for u in hits] == ["c", "b", "a"]
        assert sorted(map(repr, knowledge.ranked)) != sorted(map(repr, plain.ranked))  # the hits carry their scores
        assert len(knowledge.ranked) == len(plain.ranked) == 3
        assert knowledge.selection is not None and knowledge.selection.evidence_tokens is None

        # Without ``max_units`` (the first-turn search) the plan's count holds, and the neighbours are not capped.
        two = await build(units, records, access, evidence=_hosted(2, reranker=SpyReranker()))
        assert [u["virtual_record_id"] for u in two.ranked if "score" in u] == ["c", "b"]
        expected = expand_neighbours([u for u in two.ranked if "score" in u], records, limit=None)
        assert two.ranked == expected and len(two.ranked) > 2
        assert set(two.virtual_record_id_to_result) == {"b", "c"}

    @pytest.mark.asyncio
    async def test_a_record_trimmed_to_fit_keeps_the_passage_the_reranker_preferred(self) -> None:
        from app.modules.retrieval.context.renderer import render_knowledge
        from app.utils.chat_helpers import CitationRefMapper

        records = {"a": _record("a")}
        # Retrieval prefers block 1; the reranker, which counts the query's words, prefers block 5.
        units = [_unit("a", 1, "weather " * 40, 0.9), _unit("a", 5, "tides moon " * 30, 0.2)]

        def render(shown: list[dict], known: dict, **kwargs: object):  # noqa: ANN202
            return render_knowledge(
                shown, known, ref_mapper=CitationRefMapper(), is_multimodal_llm=False, by_relevance=True, **kwargs,
            )

        # Room for either passage, not for both.
        room = max(len(render([unit], records).text) for unit in units) + 10
        build = TestBuilder()._build
        for evidence, kept in (
            ({}, 1),
            ({"evidence": _hosted(2, reranker=SpyReranker())}, 5),
            ({"evidence": _hosted(2, reranker=SpyReranker(fail=RuntimeError("down")))}, 1),
        ):
            knowledge = await build(units, records, {"a": {}}, max_units=2, **evidence)
            rendered = render(knowledge.ranked, knowledge.virtual_record_id_to_result, max_chars=room)
            assert [unit["block_index"] for unit in rendered.units] == [kept]

    def test_carrying_an_order_raises_a_score_only_where_a_later_one_is_not_below_it(self) -> None:
        from app.modules.retrieval.context.ranking import carrying_order

        units = [_unit("a", 0, "x", 0.2), _unit("a", 1, "y", 0.9), _unit("a", 2, "z", 0.5), {"content": "no score"}]
        carried = carrying_order(units)
        assert rank_units(carried) == carried and [u["content"] for u in carried] == ["x", "y", "z", "no score"]
        assert [u["score"] for u in carried[1:]] == [0.9, 0.5, 0.0] and 0.9 < carried[0]["score"] < 0.9001
        assert units[0]["score"] == 0.2  # copies: the caller's units are left as they were


def test_a_shared_word_with_a_digit_counts_twice_and_a_common_one_less() -> None:
    # "wx-7" (a digit) in one text, "widget" in one text, "moon" in both.
    assert overlap_scores("widget WX-7 moon", ["widget moon", "WX-7 moon", "nothing"]) == [1.5, 2.5, 0]
