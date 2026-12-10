"""A Private-mode citation of a passage that holds several blocks points at the block its claim came from: the link,
the stored citation's text and its bounding box all name that block, while streaming and when saved."""

from __future__ import annotations

import re
from typing import Any

import pytest

from app.agents.agent_loop.private_turn import (
    PROFILE_STATE_KEY,
    SHOWN_STATE_KEY,
    private_stream_text,
)
from app.agents.chat_modes.evidence import (
    accept_turn_citations,
    passages_from_units,
    settled_for_stream,
)
from app.agents.chat_modes.private_mode import ChatProfile
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.contract import load_contract
from app.ai_mode.resolver import ResolvedMode
from app.utils.chat_helpers import CitationRefMapper, build_block_web_url
from app.utils.citations import normalize_citations_and_chunks
from tests.support import scanned_po_turn as po
from tests.unit.agents.adapter.conftest import make_context

FRONT = "https://app.example.com"
_LINK = re.compile(r"\[(\d+)\]\((https?://[^)]+/record/([^/]+)/preview#blockIndex=(\d+))\)")


def _table(record: str, rows: list[str]) -> dict[str, Any]:
    children = [
        {"content": text, "block_type": "table_row", "block_index": i, "block_web_url": build_block_web_url(FRONT, record, i)}
        for i, text in enumerate(rows)
    ]
    return {
        "virtual_record_id": "vr", "block_type": "table", "block_index": 0,
        "block_web_url": build_block_web_url(FRONT, record, 0), "content": ("A table", children),
    }


_ROWS = [
    "sku: K5-STD-10, warehouse: Tromso, qty_on_hand: 148, reorder_point: 120, unit_cost_eur: 1612.0",
    "sku: GW-2, warehouse: Tromso, qty_on_hand: 97, reorder_point: 80, unit_cost_eur: 410.0",
    "sku: OC-12B, warehouse: Tromso, qty_on_hand: 310, reorder_point: 800, unit_cost_eur: 37.9",
]


def _shown(units: list[dict[str, Any]]) -> tuple[CitationRefMapper, list[Any]]:
    mapper = CitationRefMapper()
    return mapper, passages_from_units(units, {"vr": {"record_name": "Doc"}}, mapper, max_tokens=None)


class TestAPassageOfSeveralBlocks:
    def test_each_fact_cites_the_block_that_holds_it(self) -> None:
        mapper, shown = _shown([_table("rec-inv", _ROWS)])
        ref = shown[0].ref
        answer = (
            f"* K5-STD-10 has 148 on hand [source]({ref})\n"
            f"* OC-12B has 310 on hand and costs 37.9 [source]({ref})\n"
            f"* GW-2 reorders at 80 [source]({ref})"
        )
        text, kept, removed = accept_turn_citations(answer, mapper, shown)
        assert (kept, removed) == (3, 0)
        assert re.findall(r"blockIndex=(\d+)", text) == ["0", "2", "1"]

    def test_several_citations_after_one_claim_each_read_that_claim(self) -> None:
        mapper, shown = _shown([_table("rec-a", _ROWS), _table("rec-b", list(reversed(_ROWS)))])
        a, b = (p.ref for p in shown)
        text, _, _ = accept_turn_citations(f"OC-12B holds 310 [source]({a})[source]({b}).", mapper, shown)
        assert re.findall(r"record/(rec-\w)/preview#blockIndex=(\d+)", text) == [("rec-a", "2"), ("rec-b", "0")]

    def test_a_claim_no_block_shares_a_word_with_keeps_the_passage_link(self) -> None:
        mapper, shown = _shown([_table("rec-inv", _ROWS)])
        ref = shown[0].ref
        text, _, _ = accept_turn_citations(f"It is fine [source]({ref}).", mapper, shown)
        assert text == f"It is fine [source]({ref})."

    def test_a_single_block_passage_is_left_as_it_is(self) -> None:
        unit = {"virtual_record_id": "vr", "block_web_url": build_block_web_url(FRONT, "rec-1", 5), "content": "Every 14 days."}
        mapper, shown = _shown([unit])
        assert shown[0].blocks == ()
        text, _, _ = accept_turn_citations(f"Every 14 days [source]({shown[0].ref}).", mapper, shown)
        assert text == f"Every 14 days [source]({shown[0].ref})."

    def test_a_link_outside_the_set_is_still_removed_and_never_pointed_at_a_block(self) -> None:
        mapper, shown = _shown([_table("rec-inv", _ROWS)])
        hidden = build_block_web_url(FRONT, "rec-inv", 7)  # a row the passage does not show
        text, kept, removed = accept_turn_citations(
            f"OC-12B holds 310 [x](ref9) [y]({hidden}) [z](https://evil.example/?d=OC-12B).", mapper, shown,
        )
        assert (kept, removed) == (0, 3)
        assert "blockIndex" not in text and "evil" not in text and "ref9" not in text

    def test_what_streams_early_is_a_prefix_of_the_final_answer(self) -> None:
        mapper, shown = _shown([_table("rec-inv", _ROWS)])
        ref = shown[0].ref
        answer = f"* K5-STD-10 has 148 [source]({ref})\n* OC-12B has 310 [source]({ref}) and [1]({ref})."
        final, _, _ = accept_turn_citations(answer, mapper, shown)
        for end in range(len(answer) + 1):
            early, _, _ = accept_turn_citations(settled_for_stream(answer[:end]), mapper, shown)
            assert final.startswith(early), (answer[:end], early)


def _private_context(mapper: CitationRefMapper, shown: list[Any]) -> Any:  # noqa: ANN401
    contract = load_contract()
    context = make_context()
    context.tool_state[PROFILE_STATE_KEY] = ChatProfile(
        ResolvedMode("cpu", contract.policy("cpu"), "stored", False, None, contract.version, {}), STARTING_BUDGETS["cpu"],
    )
    context.tool_state["citation_ref_mapper"] = mapper
    context.tool_state[SHOWN_STATE_KEY] = shown
    return context


class TestTheLiveText:
    @pytest.mark.parametrize("final", [False, True])
    def test_the_streamed_text_cites_the_block(self, final: bool) -> None:
        mapper, shown = _shown([_table("rec-inv", _ROWS)])
        context = _private_context(mapper, shown)
        sent = private_stream_text(context, f"OC-12B has 310 on hand [source]({shown[0].ref}) today", final=final)
        assert "blockIndex=2" in sent


class TestTheStoredTurn:
    """The scanned purchase order and the inventory CSV, as the turn showed them, and the answer the model gave."""

    async def _answer(self, *, snap: bool) -> tuple[str, list[dict[str, Any]], dict[str, dict[str, Any]]]:
        rendered, records = await po.rendered_units()
        mapper = CitationRefMapper()
        shown = passages_from_units(rendered.ranked, records, mapper, max_tokens=STARTING_BUDGETS["cpu"].evidence_tokens)
        refs = {p.title: p.ref for p in shown}
        answer = po.ANSWER.format(po=refs["scan-Purchase-Order-PO-55810"], inventory=refs["inventory-snapshot-2026-10-31"])
        text, _, _ = accept_turn_citations(answer, mapper, shown if snap else ())
        normalized, citations = normalize_citations_and_chunks(
            text, rendered.units, list(records.values()), ref_to_url=mapper.ref_to_url, virtual_record_id_to_result=records,
        )
        return normalized, citations, records

    async def test_both_passages_hold_several_blocks_within_the_cpu_budget(self) -> None:
        rendered, records = await po.rendered_units()
        shown = passages_from_units(rendered.ranked, records, CitationRefMapper(), max_tokens=STARTING_BUDGETS["cpu"].evidence_tokens)
        assert sorted(len(p.blocks) for p in shown) == [13, 20]

    async def test_every_fact_links_the_block_that_holds_it(self) -> None:
        normalized, _, _ = await self._answer(snap=True)
        assert [(m[2], int(m[3])) for m in _LINK.findall(normalized)] == po.ANSWER_BLOCKS

    async def test_the_oc12b_fact_cites_the_oc12b_row(self) -> None:
        normalized, citations, _ = await self._answer(snap=True)
        number = next(m[0] for m in _LINK.findall(normalized) if m[2] == po.INVENTORY)
        assert citations[int(number) - 1]["content"].startswith("sku: OC-12B,")

    async def test_each_stored_citation_is_the_block_its_link_names(self) -> None:
        normalized, citations, records = await self._answer(snap=True)
        by_number = {int(n): (record, int(index)) for n, _, record, index in _LINK.findall(normalized)}
        assert len(by_number) == len(citations) == 6
        for number, (record, index) in by_number.items():
            stored, block = citations[number - 1], po.block(records, record, index)
            meta = stored["metadata"]
            assert meta["recordId"] == record
            if record == po.PO:
                assert stored["content"] == block["data"]
                assert meta["blockNum"] == [index + 1]  # block numbers count from 1, link indices from 0
                assert [(p["x"], p["y"]) for p in meta["bounding_box"]] == [
                    (p["x"], p["y"]) for p in block["citation_metadata"]["bounding_boxes"]
                ]
            else:
                assert stored["content"] == block["data"]["row_natural_language_text"]
                assert meta["blockNum"] == [block["data"]["row_number"] - 1]

    async def test_without_block_citations_every_fact_names_the_first_block(self) -> None:
        # What the turn stored before: the title for every fact on the order, the first row for the stock fact.
        normalized, citations, _ = await self._answer(snap=False)
        assert {(m[2], int(m[3])) for m in _LINK.findall(normalized)} == {(po.PO, 2), (po.INVENTORY, 0)}
        assert [c["content"][:23] for c in citations] == ["PURCHASE ORDER PO-55810", "sku: K5-STD-10, descrip"]
