"""A server read that returns nothing restores the ordinary evidence: within the ordinary share, with the partial
state and the placed tokens measured on what the message now holds."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from app.agents.agent_loop.private_turn import (
    PARTIAL_EVIDENCE_STATE_KEY,
    PLACED_TOKENS_STATE_KEY,
    SHOWN_STATE_KEY,
)
from app.agents.chat_modes.evidence import passages_from_units
from app.agents.chat_modes.prefetch import PrefetchResult
from app.agents.chat_modes.setup import _evidence_message, _restore_ordinary_evidence
from app.ai_mode.tokens import estimate_tokens
from app.utils.chat_helpers import CitationRefMapper, build_block_web_url


def _unit(record: str, index: int, text: str) -> dict[str, Any]:
    return {"virtual_record_id": f"vr-{record}", "block_index": index,
            "block_web_url": build_block_web_url("https://app.test", f"rec-{record}", index),
            "content": text, "metadata": {"recordId": f"rec-{record}", "recordName": f"Doc {record}"}}


def _record(record: str, blocks: int) -> dict[str, Any]:
    return {"id": f"rec-{record}", "record_name": f"Doc {record}",
            "block_containers": {"blocks": [{"index": i, "type": "text", "data": f"{record} {i}"} for i in range(blocks)],
                                 "block_groups": []}}


class _Goal(SimpleNamespace):
    def request_text(self) -> str:
        return f"Summarize the plan.\n\n{self.attachment_text}"


def _restore(share: int, shown_before: tuple[int, ...] = (5,)) -> tuple[SimpleNamespace, _Goal, list[Any]]:
    words = "Action item with an owner, a due date and evidence. "
    units = [_unit("a", i, f"A{i}: " + words * 6) for i in range(6)] + [_unit("b", 0, "B0: " + words * 6)]
    records = {"vr-a": _record("a", 40), "vr-b": _record("b", 1)}
    mapper = CitationRefMapper()
    # What the read turn had shown before the read failed: the plan's last passage only.
    before = passages_from_units([units[i] for i in shown_before], records, mapper, max_tokens=None)
    shown = _evidence_message([], before, "")
    goal = _Goal(attachment_text=shown)
    prefetch = PrefetchResult(
        formatted_context="", final_results=units, virtual_record_id_to_result=records, tool_records=[],
        citation_ref_mapper=mapper, is_empty=False, ranked_results=units,
    )
    context = SimpleNamespace(tool_state={SHOWN_STATE_KEY: before, "citation_ref_mapper": mapper,
                                          "final_results": list(units), "virtual_record_id_to_result": dict(records)})
    fallback = {"units": units, "records": records, "share": share, "mapper": mapper, "notes": [],
                "prefetch": prefetch, "shown": shown}
    _restore_ordinary_evidence(context, goal, fallback)  # type: ignore[arg-type]
    return context, goal, before


def test_the_restored_evidence_stays_within_the_ordinary_share() -> None:
    share = 300
    context, _, before = _restore(share)
    passages = context.tool_state[SHOWN_STATE_KEY]
    assert {p.ref for p in before} <= {p.ref for p in passages}, "a passage already shown stays"
    assert sum(p.tokens for p in passages) <= share


def test_the_placed_tokens_count_the_message_once() -> None:
    context, goal, _ = _restore(300)
    assert context.tool_state[PLACED_TOKENS_STATE_KEY] == estimate_tokens(goal.request_text())


def test_the_partial_record_set_is_measured_after_the_restore() -> None:
    context, _, _ = _restore(300)
    assert context.tool_state[PARTIAL_EVIDENCE_STATE_KEY] == {"rec-a"}, "the plan is shown in part; B is whole"


def test_the_note_counts_the_first_record_still_shown_in_part() -> None:
    # Led by a record shown whole (B, one block): the note's counts are the plan's (A), which is still partial.
    from app.agents.agent_loop.private_turn import PARTIAL_COVERAGE_STATE_KEY
    from app.agents.chat_modes.setup import _note_lead_coverage

    units = [_unit("b", 0, "B0: the whole short note."), _unit("a", 0, "A0: first action."), _unit("a", 1, "A1: next.")]
    records = {"vr-a": _record("a", 40), "vr-b": _record("b", 1)}
    mapper = CitationRefMapper()
    passages = passages_from_units(units, records, mapper, max_tokens=None)
    context = SimpleNamespace(tool_state={"final_results": units, "virtual_record_id_to_result": records})
    _note_lead_coverage(context, passages, mapper)  # type: ignore[arg-type]
    assert context.tool_state[PARTIAL_COVERAGE_STATE_KEY] == (2, 40, "Doc a", "rec-a")


def test_no_id_is_kept_for_a_passage_the_restore_leaves_out() -> None:
    context, _, before = _restore(300)
    mapper = context.tool_state["citation_ref_mapper"]
    shown = {p.ref for p in context.tool_state[SHOWN_STATE_KEY]}
    assert set(mapper.ref_to_url) <= shown, "every id on the turn's mapper is a passage the message shows"


def test_a_passage_shown_before_and_kept_is_charged_once() -> None:
    # The passage shown before the read is also among the ordinary ones: it is charged once, with the rest.
    # Shown before: the plan's first passage (also ordinary) and the other record's (not ordinary).
    share = 300
    context, _, before = _restore(share, shown_before=(0, 6))
    passages = context.tool_state[SHOWN_STATE_KEY]
    assert {p.ref for p in before} <= {p.ref for p in passages}
    assert len({p.ref for p in passages}) == len(passages)
    assert sum(p.tokens for p in passages) <= share
