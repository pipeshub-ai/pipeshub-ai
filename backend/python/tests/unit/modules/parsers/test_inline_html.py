"""The inline HTML rule reads what markdown-it's own does, in time that grows with the text."""

import random

import pytest
from markdown_it import MarkdownIt

from app.modules.parsers.markdown.inline_html import with_linear_inline_html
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


@pytest.mark.parametrize("opener", ["<!-- ", "<?x ", "<![CDATA[ "])
def test_many_unclosed_openers_in_one_paragraph_are_read_quickly(opener: str) -> None:
    """Each was read to the end of the paragraph again: 8 to 47 seconds of CPU for these."""
    with thread_cpu() as spent:
        container = MarkdownToBlocksConverter().convert("x " + opener * 20_000)
    assert container.blocks
    assert spent.seconds < 6
