"""What a tile may claim (``tiles.verdict``), rule by rule and over every combination of facts: the first rule that fits
decides, no combination is left out, and a number is never shown beside a reason that denies it."""

from __future__ import annotations

import itertools

import pytest

from tests.unit.modules.retrieval.record_query_reference import tiles as t
from tests.unit.modules.retrieval.record_query_reference.tiles import Facts

RULES: list[tuple[str, Facts, tuple[str, str | None, str]]] = [
    ("the tile cannot be served", Facts(unsupported=True, total=3), ("unsupported", None, t.NOTHING)),
    ("access was not read", Facts(access_unread=True, names_unseen=True), ("failed", "unavailable", t.NOTHING)),
    ("names what they are not shown, no match", Facts(names_unseen=True), ("partial", "nothing_visible", t.NOTHING)),
    ("timed out", Facts(run="timed_out"), ("failed", "too_slow", t.NOTHING)),
    ("failed", Facts(run="failed"), ("failed", "unavailable", t.NOTHING)),
    ("too broad", Facts(run="too_broad"), ("failed", "too_broad", t.NOTHING)),
    ("no match yet", Facts(left=True, undecided=2), ("partial", "unfinished", t.NOTHING)),
    ("no match, some not judged", Facts(undecided=2), ("partial", "undecided", t.NOTHING)),
    ("no match, source unsettled", Facts(settled=False), ("partial", "undecided", t.NOTHING)),
    ("mine, and no role anywhere", Facts(needs_me=True, holds_a_role="no"), ("partial", "no_account_matched", t.NOTHING)),
    ("mine, roles not known", Facts(needs_me=True, holds_a_role="unknown"), ("partial", "unfinished", t.NOTHING)),
    ("mine, roles not asked", Facts(needs_me=True, holds_a_role="not_asked"), ("partial", "unfinished", t.NOTHING)),
    ("a true zero", Facts(needs_me=True), ("ok", None, t.VALUE)),
    ("a sum over nothing", Facts(counts=False), ("ok", None, t.VALUE)),
    ("an average, smallest or largest over nothing", Facts(counts=False, adds_up=False), ("ok", None, t.NO_VALUES)),
    ("a count so far", Facts(total=3, left=True), ("partial", "at_least", t.VALUE)),
    ("a count, some not judged", Facts(total=3, undecided=1), ("partial", "at_least", t.VALUE)),
    # Half a line looks like a fall, so it is not drawn.
    ("a line so far", Facts(total=3, line=True, left=True, undecided=1), ("partial", "unfinished", t.LOWER_BOUND)),
    ("a line, some not judged", Facts(total=3, line=True, undecided=1), ("partial", "unfinished", t.LOWER_BOUND)),
    ("a line, source unsettled", Facts(total=3, line=True, settled=False), ("partial", "source_unsettled", t.VALUE)),
    ("a sum so far", Facts(total=3, counts=False, left=True, undecided=1, with_number=3), ("partial", "unfinished", t.LOWER_BOUND)),
    ("a sum, some not judged", Facts(total=3, counts=False, undecided=1, with_number=3), ("partial", "undecided", t.LOWER_BOUND)),
    ("source unsettled", Facts(total=3, settled=False), ("partial", "source_unsettled", t.VALUE)),
    ("source unsettled, an average", Facts(total=3, counts=False, adds_up=False, settled=False, with_number=1), ("partial", "source_unsettled", t.VALUE)),
    ("source unsettled, a sum", Facts(total=3, counts=False, settled=False, with_number=1), ("partial", "source_unsettled", t.VALUE)),
    ("source unsettled, a sum of no numbers", Facts(total=3, counts=False, settled=False), ("partial", "undecided", t.NOTHING)),
    ("source unsettled, an average of no numbers", Facts(total=3, counts=False, adds_up=False, settled=False), ("partial", "undecided", t.NOTHING)),
    ("a sum of no numbers", Facts(total=3, counts=False), ("ok", None, t.NO_VALUES)),
    ("a sum", Facts(total=3, counts=False, with_number=1), ("ok", None, t.VALUE)),
    ("a count", Facts(total=3, names_unseen=True), ("ok", None, t.VALUE)),
]

EVERY = [f for facts in itertools.product(
    (0, 3), (True, False), (False, True), (False, True), (False, True), ("finished", "timed_out", "failed", "too_broad"),
    (False, True), (0, 2), (True, False), (False, True), ("yes", "no", "unknown", "not_asked"), (0, 1), (True, False),
    (False, True),
) if ((f := Facts(*facts)).adds_up or not f.counts)  # a count always adds up
    and (f.run == "finished" or not f.total)]  # refused, below


def _second_reading(f: Facts) -> tuple[str, str | None, str]:
    """The same rules written a second time, by someone who had not read ``verdict``."""
    if f.unsupported:
        return "unsupported", None, t.NOTHING
    if f.access_unread:
        return "failed", "unavailable", t.NOTHING
    has_result = f.run == "finished"
    if f.names_unseen and not (has_result and f.total > 0):
        return "partial", "nothing_visible", t.NOTHING
    if not has_result:
        return "failed", {"timed_out": "too_slow", "failed": "unavailable", "too_broad": "too_broad"}[f.run], t.NOTHING
    if f.total == 0:
        if f.left:
            return "partial", "unfinished", t.NOTHING
        if f.undecided or not f.settled:
            return "partial", "undecided", t.NOTHING
        if f.needs_me and f.holds_a_role == "no":
            return "partial", "no_account_matched", t.NOTHING
        if f.needs_me and f.holds_a_role in ("unknown", "not_asked"):
            return "partial", "unfinished", t.NOTHING
        return "ok", None, t.VALUE if f.adds_up else t.NO_VALUES
    if f.line:
        if f.left or f.undecided:
            return "partial", "unfinished", t.LOWER_BOUND
    elif f.counts:
        if f.left or f.undecided:
            return "partial", "at_least", t.VALUE
    else:
        if f.left:
            return "partial", "unfinished", t.LOWER_BOUND
        if f.undecided:
            return "partial", "undecided", t.LOWER_BOUND
    if not f.settled:
        if not f.counts and not f.with_number:
            return "partial", "undecided", t.NOTHING
        return "partial", "source_unsettled", t.VALUE
    if not f.counts and not f.with_number:
        return "ok", None, t.NO_VALUES
    return "ok", None, t.VALUE


def test_two_readings_of_the_rules_agree_on_every_combination() -> None:
    assert [f for f in EVERY if t.verdict(f) != _second_reading(f)] == []


@pytest.mark.parametrize("facts", [
    *(Facts(run=run, total=3, names_unseen=unseen) for run in ("timed_out", "failed", "too_broad") for unseen in (False, True)),
    Facts(run="paused"),
], ids=str)
def test_a_total_from_a_run_without_a_result_and_an_unknown_ending_are_refused(facts: Facts) -> None:
    with pytest.raises(ValueError, match="gave no result"):
        t.verdict(facts)


@pytest.mark.parametrize(("facts", "wanted"), [r[1:] for r in RULES], ids=[r[0] for r in RULES])
def test_each_rule_gives_its_result(facts: Facts, wanted: tuple[str, str | None, str]) -> None:
    assert t.verdict(facts) == wanted


def test_every_combination_has_a_result_that_a_rule_names() -> None:
    assert {t.verdict(f) for f in EVERY} == {wanted for _, _, wanted in RULES}


def test_a_zero_is_shown_only_for_a_count_or_a_sum_and_when_every_record_was_judged() -> None:
    zeros = [f for f in EVERY if not f.total and t.verdict(f) == ("ok", None, t.VALUE)]
    assert zeros
    assert not [f for f in zeros if not f.adds_up or f.left or f.undecided or not f.settled or f.run != "finished"
                or f.names_unseen or (f.needs_me and f.holds_a_role != "yes")]


def test_a_line_is_drawn_only_when_every_record_was_judged() -> None:
    drawn = [f for f in EVERY if f.line and f.total and t.verdict(f)[2] == t.VALUE]
    assert drawn
    assert not [f for f in drawn if f.left or f.undecided]


def test_only_at_least_and_source_unsettled_carry_a_value_beside_a_reason() -> None:
    carrying = {reason for status, reason, carries in map(t.verdict, EVERY) if status == "partial" and carries == t.VALUE}
    assert carrying == {"at_least", "source_unsettled"}
    always = {carries for _, reason, carries in map(t.verdict, EVERY) if reason in carrying}
    assert always == {t.VALUE}
