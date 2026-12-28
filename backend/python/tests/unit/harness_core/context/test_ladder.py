"""P4.2 LD-1, LD-2, LD-3 (choice), LD-4, LD-5 on the pure ladder."""

from __future__ import annotations

from dataclasses import replace

import pytest

from harness_core.context import (
    Compaction,
    LadderPolicy,
    Measurement,
    SeqSpan,
    plan_reduction,
)
from harness_core.context.ladder import sized_from
from harness_core.context.types import HistoryItem
from harness_core.kernel.core.messages import AssistantMessage, TextPart, UserMessage

from .support import session

WINDOW = 100_000


def _plan(items: list, tokens: int, **kwargs: object):  # noqa: ANN202
    return plan_reduction(items, measurement=Measurement(seq=99, tokens=tokens), window_tokens=WINDOW, **kwargs)  # type: ignore[arg-type]


def test_ld1_at_or_below_half_nothing() -> None:
    assert _plan(session(8), 50_000) is None


def test_ld2_above_half_clears_results_older_than_the_recent_turns() -> None:
    items = session(8)  # input, 8 tool turns, answer
    reduction = _plan(items, 60_000, policy=LadderPolicy(keep_recent_turns=3))
    assert reduction is not None and reduction.kind == "clear"
    # The last three responses (turns 7, 8 and the answer) stay.
    assert reduction.span == SeqSpan(items[1].first_seq, items[6].last_seq)


def test_ld2_what_is_cleared_is_not_cleared_again() -> None:
    items = session(8)
    first = _plan(items, 60_000)
    assert first is not None
    assert _plan(items, 60_000, cleared=[first.span]) is None


def test_ld3_above_eighty_percent_compacts_from_the_start() -> None:
    items = session(8)
    reduction = _plan(items, 81_000)
    assert reduction is not None and reduction.kind == "compact"
    assert reduction.span == SeqSpan(1, items[6].last_seq)
    covered = Compaction(reduction.span, "s")
    # Still above 80% after a compaction that covers everything before the recent turns: the rung escalates to
    # keeping the newest turn alone instead of doing nothing (BUDGETEND), then has nothing left.
    escalated = _plan(items, 81_000, compactions=[covered])
    assert escalated is not None and escalated.span == SeqSpan(1, items[8].last_seq)
    assert _plan(items, 81_000, compactions=[covered, Compaction(escalated.span, "s2")]) is None
    assert _plan(items, 81_000, compactions=[covered], policy=LadderPolicy(keep_recent_share=None)) is None


def test_ld4_a_rising_measurement_clears_before_it_compacts() -> None:
    items = session(8)
    rungs = [_plan(items, int(WINDOW * level)) for level in (0.4, 0.6, 0.85)]
    assert [r.kind if r else None for r in rungs] == [None, "clear", "compact"]
    for level in (0.5, 0.79, 0.8):
        reduction = _plan(items, int(WINDOW * level))
        assert reduction is None or reduction.kind != "compact"


def test_ld5_the_ladder_reads_the_provider_s_count_not_the_text() -> None:
    # A history whose text any estimate would call full, measured by the provider at 10%.
    items = session(8, result_chars=60_000)
    assert _plan(items, 10_000) is None
    # A short history the provider counts at 90% is compacted.
    reduction = _plan(session(4), 90_000)
    assert reduction is not None and reduction.kind == "compact"


def test_ld6_one_reduction_per_measurement() -> None:
    items = session(8)
    stale = Measurement(seq=40, tokens=90_000)
    assert plan_reduction(items, measurement=stale, window_tokens=WINDOW, reduced_at_seq=40) is None
    assert plan_reduction(items, measurement=stale, window_tokens=WINDOW, reduced_at_seq=39) is not None


def test_no_measurement_no_reduction() -> None:
    assert plan_reduction(session(8), measurement=None, window_tokens=WINDOW) is None


def test_too_little_history_is_left_alone() -> None:
    assert _plan(session(1), 95_000) is None


def test_a_pinned_history_item_is_never_in_a_reduction_range() -> None:
    """A run whose host pinned its earlier turns renders them as one item at sequence 0, before the journal's own
    (``_pinned_items``). It is no journal range: a compaction or clearing that starts there reads the journal after
    ``-1``, which Node refuses. Reductions start at the journal's first item, and the pinned turns stay verbatim."""
    from dataclasses import replace

    items = session(8)
    pinned = replace(items[0], first_seq=0, last_seq=0)
    with_pin = [pinned, *items]
    compact = _plan(with_pin, 81_000)
    assert compact is not None and compact.kind == "compact"
    assert compact.span.from_seq >= 1
    assert compact.span == _plan(items, 81_000).span  # type: ignore[union-attr]
    clear = _plan(with_pin, 60_000, policy=LadderPolicy(keep_recent_turns=3))
    assert clear is not None and clear.span.from_seq >= 1
    assert _plan([pinned], 99_000) is None


# ---- sized_from: where an item's size can move the plan (a note sized unresolved at pre-run, resolved after) ----

SIZED_WINDOW = 10_000


def _turns(note_at: int | None, note_chars: int) -> list[HistoryItem]:
    """Five turns of a question and a 600-token answer, a resolved note inserted at ``note_at``, numbered in order."""
    items: list[HistoryItem] = []
    for n in range(5):
        items.append(HistoryItem(0, 0, (UserMessage(content=f"question {n}"),)))
        items.append(HistoryItem(0, 0, (AssistantMessage(content=[TextPart(text="a" * 2_400)]),)))
    if note_at is not None:
        note = HistoryItem(0, 0, (UserMessage(content="n" * note_chars, injected=True),), note=("standing", "h"))
        items.insert(note_at, note)
    return [replace(item, first_seq=seq, last_seq=seq) for seq, item in enumerate(items, start=1)]


@pytest.mark.parametrize(
    ("case", "note_at", "policy", "covered_to"),
    [
        ("before", 2, LadderPolicy(), None),
        ("at", 6, LadderPolicy(), None),
        ("after", 10, LadderPolicy(), None),
        # Everything before the kept tail already compacted: the small note escalates to keeping one turn.
        ("escalation_before", 2, LadderPolicy(), 6),
        # The deciding note ends up inside the planned span: a test of "a note after the span" would miss it.
        ("escalation_at", 6, LadderPolicy(), 5),
        ("no_budget", 6, LadderPolicy(keep_recent_share=None), None),
    ],
)
def test_ld6_a_note_before_where_sizes_are_read_never_moves_the_plan(
    case: str, note_at: int, policy: LadderPolicy, covered_to: int | None
) -> None:
    plans = []
    for chars in (40, 8_000):  # about 10 tokens and about 2,000
        items = _turns(note_at, chars)
        compactions = [Compaction(SeqSpan(1, covered_to), "s")] if covered_to else []
        sized = sized_from(items, policy=policy, window_tokens=SIZED_WINDOW)
        in_tail = sized is not None and items[note_at].first_seq >= sized
        plans.append(plan_reduction(
            items, measurement=Measurement(seq=99, tokens=9_000), window_tokens=SIZED_WINDOW,
            compactions=compactions, policy=policy,
        ))
    assert in_tail == (case in ("at", "after", "escalation_at")), case
    if not in_tail:
        assert plans[0] == plans[1], case
    else:
        assert plans[0] != plans[1], f"{case}: a note there does move the plan, so the guard is needed"
    if case == "escalation_before":
        assert plans[0] is not None and plans[0].span == SeqSpan(1, 10), "escalated: only the newest turn kept"
    if case == "escalation_at":
        assert plans[0] is not None and plans[0].span.to_seq >= items[note_at].first_seq, "the note is inside the span"


def test_ld6_few_responses_read_no_size() -> None:
    items = _turns(None, 0)[:6]  # three responses, three kept
    assert sized_from(items, policy=LadderPolicy(), window_tokens=SIZED_WINDOW) is None
