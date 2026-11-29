"""Block-level ranking and scores."""
import pytest

from tests.evals.point_policy.metrics import (
    Outcome,
    by_kind,
    outcome,
    paired_delta,
    summarize,
    units_from_payloads,
)


def _p(block: str, vrid: str = "v", rows: list[str] | None = None) -> dict:
    meta = {"blockId": block, "virtualRecordId": vrid}
    if rows:
        meta["rowBlockIds"] = rows
    return {"metadata": meta}


def test_a_blocks_sentence_points_take_one_rank() -> None:
    units = units_from_payloads([_p("b1"), _p("b1"), _p("b2"), _p("b1")])
    assert [u.blocks for u in units] == [("b1",), ("b2",)]


def test_a_row_group_is_one_unit_holding_every_row() -> None:
    units = units_from_payloads([_p("r0", rows=["r0", "r1", "r2"]), _p("t")])
    o = outcome("row_cell", units, "r2", "v", {"r0": 10, "r1": 10, "r2": 10, "t": 5})
    assert o.rank == 1 and o.context_blocks == 4 and o.context_chars == 35


def test_a_payload_without_a_block_is_skipped() -> None:
    assert units_from_payloads([{"metadata": {}}, {}, _p("b")])[0].blocks == ("b",)


def test_a_miss_has_no_rank_and_record_rank_is_separate() -> None:
    units = units_from_payloads([_p("x", "v"), _p("y", "w")])
    o = outcome("sentence_long", units, "z", "w", {})
    assert o.rank is None and o.record_rank == 2 and o.units == 2


def test_summary_rates() -> None:
    outs = [Outcome("k", r, r, 3, 1, 1) for r in (1, 2, 6, None)]
    s = summarize(outs)
    assert s["n"] == 4
    assert s["hit@1"] == 0.25 and s["hit@5"] == 0.5 and s["hit@10"] == 0.75
    assert s["mrr@10"] == pytest.approx((1 + 0.5 + 1 / 6) / 4)
    assert summarize([]) == {"n": 0}


def test_by_kind_adds_all() -> None:
    outs = [Outcome("a", 1, 1, 1, 1, 1), Outcome("b", None, None, 0, 0, 0)]
    groups = by_kind(outs)
    assert set(groups) == {"a", "b", "all"} and len(groups["all"]) == 2


def test_paired_delta_flags_a_clear_loss_and_passes_a_tie() -> None:
    base = [Outcome("k", 1, 1, 1, 1, 1)] * 100
    worse = [Outcome("k", None, None, 1, 1, 1)] * 20 + [Outcome("k", 1, 1, 1, 1, 1)] * 80
    loss = paired_delta(base, worse, margin=0.02)
    assert loss["hit@10"]["delta"] == pytest.approx(-0.2) and not loss["non_inferior"]
    tie = paired_delta(base, base, margin=0.02)
    assert tie["hit@10"]["delta"] == 0 and tie["non_inferior"]
    with pytest.raises(ValueError, match="same queries"):
        paired_delta(base, base[:1], margin=0.02)


def test_a_drop_in_mrr_alone_fails_non_inferiority() -> None:
    base = [Outcome("k", 1, 1, 1, 1, 1)] * 100
    lower = [Outcome("k", 4, 1, 1, 1, 1)] * 100  # still in the top ten, three ranks down
    d = paired_delta(base, lower, margin=0.02, mrr_margin=0.03)
    assert d["hit@10"]["delta"] == 0 and d["mrr@10"]["delta"] == pytest.approx(-0.75)
    assert not d["non_inferior"]
