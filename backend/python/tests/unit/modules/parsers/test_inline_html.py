"""The inline HTML rule reads what markdown-it's own does, in time that grows with the text."""

import random
from collections.abc import Callable

import pytest
from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline

from app.modules.parsers.markdown.inline_html import (
    _html_inline,
    with_linear_inline_html,
)
from app.modules.parsers.markdown.markdown_to_blocks import MarkdownToBlocksConverter
from tests.support.cpu_budget import thread_cpu

_PIECES = ("<a ", "</a>", "<!-- ", "-->", "<!-->", "--->", "<?x ", "?>", "<!A ", ">", "<![CDATA[", "]]>", "<b c='d'>", "<br/>",
           "<http://x>", "[", "](u)", "![", '"', "'", "\\", "`", "*", "-", " ", "x", "\n", "\n\n")


def test_it_renders_what_the_library_renders() -> None:
    theirs, ours = MarkdownIt("commonmark"), with_linear_inline_html(MarkdownIt("commonmark"))
    pick = random.Random(1)
    for _ in range(3000):
        text = "".join(pick.choice(_PIECES) for _ in range(pick.randint(1, 14)))
        assert ours.render(text) == theirs.render(text), text


def _growth(read: Callable[[int], None], size: int) -> float:
    """How much more CPU four times the text takes: about 4 when linear (up to 7 measured), 16 when quadratic."""
    def cost(n: int) -> float:
        costs = []
        for _ in range(2):
            with thread_cpu() as spent:
                read(n)
            costs.append(spent.seconds)
        return min(costs)
    return cost(4 * size) / cost(size)


@pytest.mark.parametrize("opener", ["<!-- ", "<?x ", "<![CDATA[ "])
def test_many_unclosed_openers_in_one_paragraph_are_read_in_linear_time(opener: str) -> None:
    """Each was read to the end of the paragraph again: 8 to 47 seconds of CPU for 20,000 of them."""
    def read(n: int) -> None:
        assert MarkdownToBlocksConverter().convert("x " + opener * n).blocks

    assert _growth(read, 5_000) < 10


@pytest.mark.parametrize("opener", ["<!-- ", "<?x ", "<![CDATA[ "])
def test_a_paragraph_with_the_text_of_an_earlier_one_is_read_in_linear_time(opener: str) -> None:
    """The rule by itself, once per opener: each call compared the whole paragraph with the earlier one."""
    md = MarkdownIt("commonmark")

    def read(n: int) -> None:
        for _ in range(2):
            state = StateInline("".join([opener] * n), md, {}, [])  # a string of its own each time
            for at in range(0, len(state.src) - len(opener), len(opener)):
                state.pos = at
                assert not _html_inline(state, silent=True)

    assert _growth(read, 50_000) < 10
