"""A sign that changes a value is table content: a box that would push one out of the evidence table keeps the evidence
table, as a letter or a digit would. Dot leaders stay outside this rule."""
from __future__ import annotations

from app.modules.parsers.pdf import table_hybrid_emit as emit
from app.modules.parsers.pdf import table_hybrid_text as tt
from tests.support.cpu_budget import thread_cpu

EV_BOX = (0.0, 0.0, 200.0, 100.0)
MODEL_BOX = (50.0, 0.0, 200.0, 100.0)  # starts between the sign and its number


def word(text: str, x0: float) -> dict:
    return {"text": text, "x0": x0, "x1": x0 + 10, "top": 40.0, "bottom": 50.0}


def test_a_minus_sign_left_outside_the_box_is_extra_content() -> None:
    words = [word("-", 40.0), word("125", 60.0)]
    assert emit.table_extra_content(EV_BOX, MODEL_BOX, words)


def test_a_dot_leader_left_outside_the_box_is_not() -> None:
    words = [word("....", 30.0), word("125", 60.0)]
    assert not emit.table_extra_content(EV_BOX, MODEL_BOX, words)


def test_a_sign_the_box_words_do_not_hold_is_counted() -> None:
    assert emit.evidence_sign_excess([["- 125"]], [word("125", 60.0)]) == 1
    assert emit.evidence_sign_excess([["(125)", "12%"]], [word("(125)", 60.0), word("12%", 80.0)]) == 0
    assert emit.evidence_sign_excess([["Total ....", "125"]], [word("Total", 60.0), word("125", 80.0)]) == 0


def test_a_long_run_of_dots_is_read_in_linear_time() -> None:
    text = "." * 20000 + "x"
    with thread_cpu() as cpu:
        assert tt.strip_leader(text) == text
    assert cpu.seconds < 0.2


def test_the_leader_rule_is_unchanged() -> None:
    cases = {
        "Total .....": "Total", "Total . . . .": "Total", "Total...": "Total...", "....": "", "a .... b": "a .... b",
        "x ....  ": "x", "": "", "  ": "  ", "x. . .": "x. . .", "Wait.\t. . .": "Wait",
    }
    for given, expected in cases.items():
        assert tt.strip_leader(given) == expected, given


# Hyphen, non-breaking hyphen, figure dash, small and fullwidth hyphen-minus, plus-minus: the text layer writes negative
# values with any of them.
DASH_VARIANTS = ("\u2010", "\u2011", "\u2012", "\u2014", "\ufe63", "\uff0d", "\u00b1")


def test_every_dash_variant_left_outside_the_box_is_extra_content() -> None:
    for sign in DASH_VARIANTS:
        assert emit.table_extra_content(EV_BOX, MODEL_BOX, [word(sign, 40.0), word("125", 60.0)]), hex(ord(sign))


def test_every_dash_variant_the_box_words_do_not_hold_is_counted() -> None:
    for sign in DASH_VARIANTS:
        assert emit.evidence_sign_excess([[f"{sign}125"]], [word("125", 60.0)]) == 1, hex(ord(sign))


def test_a_compound_sign_word_is_content() -> None:
    for text in ("+/-", "-%", "(-)", "\u2011%", "+/\u2212"):
        assert tt.is_content_word(text), text


def test_words_of_dots_slashes_or_currency_alone_are_not_content() -> None:
    for text in ("....", ". . .", "/", "//", "$", "", " "):
        assert not tt.is_content_word(text), text


def test_a_compound_sign_word_the_model_omits_is_word_loss() -> None:
    words = [word("Change", 0.0), word("+/-", 40.0), word("-%", 80.0), word("12", 120.0)]
    assert tt.unassigned_content(words, emitted_ids={0, 3}, dropped_ids=set()) == [1, 2]
