"""Text a model or a page writes is read in linear time: each of these doubled its time with every repeated mark.
CI tier: unit (python-unit shards)."""
from __future__ import annotations

from app.harness.grounding import card_answers
from app.modules.parsers.html_parser.html_to_blocks import _pixel_size
from app.utils.answer_links import _fenced_blocks, _flatten_unusable_markdown_links
from tests.support.cpu_budget import thread_cpu


def test_a_run_of_quote_marks_is_read_at_once() -> None:
    with thread_cpu() as cpu:
        for mark in (">", "> ", ">\t", ">   "):
            assert _fenced_blocks("```\n" + mark * 5_000 + "x") == [(0, 5 + 5_000 * len(mark))]
            assert _fenced_blocks(mark * 5_000 + "x") == []
    assert cpu.seconds < 2.5


def test_a_quoted_fence_is_still_found() -> None:
    text = "> >  > ```py\n> > > [a](b)\n> > > ```\nafter"
    assert _fenced_blocks(text) == [(0, len(text) - len("after"))]


def test_a_size_with_a_run_of_spaces_is_read_at_once() -> None:
    with thread_cpu() as cpu:
        assert _pixel_size("1" + " " * 60_000 + "x") is None
    assert cpu.seconds < 2.5
    assert [_pixel_size(v) for v in ("24", " 24.5 px ", "24px", "50%")] == [24, 24, 24, None]


def test_links_past_a_run_of_open_brackets_are_read_at_once() -> None:
    run = "[" * 60_000
    with thread_cpu() as cpu:
        assert _flatten_unusable_markdown_links("[x](/a) " + run) == "[x](/a) " + run  # nothing closes the run
        # The link after the run is still found, and a target no reader can open still goes.
        assert _flatten_unusable_markdown_links(run + "x](javascript:1)") == run[:-9] + "[" * 8 + "x"
    assert cpu.seconds < 2.5


def test_a_card_reply_of_blank_lines_is_read_at_once() -> None:
    with thread_cpu() as cpu:
        assert card_answers("\n" * 60_000 + "x") == {}
        assert list(card_answers("\n" * 50_000 + '1. "Which one?" → The first').values()) == ["The first"]
    assert cpu.seconds < 2.5
