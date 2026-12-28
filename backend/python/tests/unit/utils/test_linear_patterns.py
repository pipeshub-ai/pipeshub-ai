"""Text a model or a page writes is read in linear time: each of these took a square of the length, or doubled its time with
every repeated mark. The lengths put such a pattern at 10 s or more, past the bound and short of the test's timeout.
CI tier: unit (python-unit shards)."""
from __future__ import annotations

from app.harness.grounding import card_answers
from app.modules.parsers.html_parser.html_to_blocks import _pixel_size
from app.utils.answer_links import _fenced_blocks, _flatten_unusable_markdown_links
from tests.support.cpu_budget import thread_cpu


def test_a_run_of_quote_marks_is_read_at_once() -> None:
    marks = (">", "> ", ">\t", ">   ")
    with thread_cpu() as cpu:
        for mark in marks:
            assert _fenced_blocks(mark * 24 + "x") == []
    assert cpu.seconds < 2.5        # before the long runs, which a pattern that doubles its time never ends
    with thread_cpu() as cpu:
        for mark in marks:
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
    run = "[" * 20_000
    with thread_cpu() as cpu:
        assert _flatten_unusable_markdown_links(run + "x](") == run + "x]("       # a link that does not close was looked for from every bracket
    assert cpu.seconds < 2.5
    # The link after the run is still found, and a target no reader can open still goes.
    assert _flatten_unusable_markdown_links(run + "x](javascript:1)") == run[:-9] + "[" * 8 + "x"


def test_a_card_reply_of_blank_lines_is_read_at_once() -> None:
    blank = "\n" * 50_000
    with thread_cpu() as cpu:
        assert card_answers(blank + '1. "Which one?"') == {}       # an answer that never comes was looked for from every blank line
    assert cpu.seconds < 2.5
    assert list(card_answers(blank + '1. "Which one?" → The first').values()) == ["The first"]
