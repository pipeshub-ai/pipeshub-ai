"""markdown-it's inline HTML rule, reading a paragraph once instead of once per ``<``."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from markdown_it.common.html_re import HTML_TAG_RE
from markdown_it.common.utils import isLinkClose, isLinkOpen

if TYPE_CHECKING:
    from markdown_it import MarkdownIt
    from markdown_it.rules_inline import StateInline

# The library's own pattern without its leading `^`, which only matches at the start of a string: the library copies the
# rest of the paragraph at each `<` to use it.
_TAG = re.compile(HTML_TAG_RE.pattern.removeprefix("^"))
# What ends each construct that may run to the end of the paragraph.
_CLOSERS = (("<!--", "-->"), ("<![CDATA[", "]]>"), ("<?", "?>"), ("<!", ">"))


def _last(closer: str, state: StateInline) -> int:
    """Where *closer* is last in this paragraph, looked for once and kept on the paragraph's own state."""
    found: dict[str, int] = state.__dict__.setdefault("_last_closers", {})
    if closer not in found:
        found[closer] = state.src.rfind(closer)
    return found[closer]


def _html_inline(state: StateInline, silent: bool) -> bool:  # noqa: FBT001 - markdown-it's rule signature
    src, pos = state.src, state.pos
    if not state.md.options.get("html", None) or src[pos] != "<" or pos + 2 >= state.posMax:
        return False
    closer = next((end for start, end in _CLOSERS if src.startswith(start, pos)), None)
    if closer is not None and _last(closer, state) < pos:
        return False  # never closed: known without reading to the end again
    match = _TAG.match(src, pos)
    if match is None:
        return False
    if not silent:
        token = state.push("html_inline", "", 0)
        token.content = match.group(0)
        if isLinkOpen(token.content):
            state.linkLevel += 1
        if isLinkClose(token.content):
            state.linkLevel -= 1
    state.pos = match.end()
    return True


def with_linear_inline_html(md: MarkdownIt) -> MarkdownIt:
    """*md* with the same inline HTML as before, in time that grows with the text and not with its square."""
    md.inline.ruler.at("html_inline", _html_inline)
    return md
