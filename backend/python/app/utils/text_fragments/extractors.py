"""Turn stored block text into the blocks of text a browser would render.

A text directive term must fit inside one rendered block (paragraph, list item,
table cell, heading), so selection has to start from blocks and not from the
raw string, which may carry markdown or HTML syntax the page never shows.
"""

from __future__ import annotations

import re
from functools import partial
from typing import TYPE_CHECKING, Protocol

import tinycss2
from markdown_it import MarkdownIt
from selectolax.lexbor import LexborHTMLParser, LexborNode

from app.utils.text_fragments.models import SourceFormat

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


class BlockTextExtractor(Protocol):
    def extract(self, text: str) -> list[str]:
        """Return rendered-text blocks in document order (not yet normalized)."""
        ...


_LINE_BREAK = re.compile(r"[\r\n\u2028\u2029]+")
# Search-result snippets join disjoint passages with an ellipsis.
_ELLIPSIS = re.compile(r"\s*(?:\.{3,}|\u2026)\s*")
# Inline HTML that ends a run of text: a line break or a replaced element.
_LINE_END_OR_NUL = re.compile(r"[\r\n\0]")
# What inline markup starts with; text without any of it is itself.
_INLINE_SYNTAX = re.compile(r"[\n\\`~*_\[<&]")
_INLINE_BOUNDARY_TAG = re.compile(r"<(?:br|img|svg|video|audio|iframe|object|embed|canvas)\b", re.IGNORECASE)


class PlainTextBlockExtractor:
    def extract(self, text: str) -> list[str]:
        blocks: list[str] = []
        for line in _LINE_BREAK.split(text):
            blocks.extend(part for part in _ELLIPSIS.split(line) if part.strip())
        return blocks


class MarkdownBlockExtractor:
    def __init__(self) -> None:
        # Block pass only: `extract_groups` runs the inline pass per token, on demand.
        self._parser = MarkdownIt("commonmark").enable(["table", "strikethrough"]).disable(["inline", "text_join"])
        self._html = HtmlBlockExtractor()

    def extract(self, text: str) -> list[str]:
        return [block for group in self.extract_groups(text) for block in group() if block.strip()]

    def extract_groups(self, text: str) -> list[Callable[[], list[str]]]:
        """One callable per block-level token, in document order, returning that token's blocks.

        Inline markup is parsed only when a token's callable runs, so a caller
        that needs only some blocks does not pay to parse the rest.
        """
        env: dict = {}
        if text[:1].isalpha() and not _LINE_END_OR_NUL.search(text):
            # One line that starts with a letter is a paragraph: no other block starts with one.
            return [partial(self._inline_token_blocks, text.strip(), env)]
        groups: list[Callable[[], list[str]]] = []
        for token in self._parser.parse(text, env):
            if token.type == "inline":
                groups.append(partial(self._inline_token_blocks, token.content, env))
            elif token.type in ("fence", "code_block"):
                groups.append(partial(_code_lines, token.content))
            elif token.type == "html_block":
                groups.append(partial(self._html.extract, token.content))
        return groups

    def _inline_token_blocks(self, content: str, env: dict) -> list[str]:
        if not _INLINE_SYNTAX.search(content):
            return [content]
        children = self._parser.inline.parse(content, self._parser, env, [])
        for child in children:
            # What the core `text_join` rule does; escapes and entities are text.
            if child.type == "text_special":
                child.type = "text"
        return self._inline_blocks(children)

    @staticmethod
    def _inline_blocks(children: list) -> list[str]:
        blocks: list[str] = []
        current: list[str] = []

        def flush() -> None:
            blocks.append("".join(current))
            current.clear()

        for child in children:
            kind = child.type
            if kind in ("text", "code_inline"):
                current.append(child.content)
            elif kind == "softbreak":
                current.append(" ")
            elif kind in ("hardbreak", "image"):
                flush()
            elif kind == "html_inline" and _INLINE_BOUNDARY_TAG.match(child.content.strip()):
                flush()
        flush()
        return blocks


def _code_lines(content: str) -> list[str]:
    return [line for line in content.splitlines() if line.strip()]


_BLOCK_TAGS = frozenset(
    """address article aside blockquote body caption dd details dialog div dl dt
    fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 header hgroup hr li
    main nav ol p pre section summary table tbody td tfoot th thead tr ul br""".split()
)
_SKIPPED_TAGS = frozenset("head script style noscript template datalist".split())
# Replaced and form-control elements contribute no text and, in Chromium's text
# search, end the run of text around them, so a term cannot span one.
_BOUNDARY_TAGS = frozenset(
    """iframe img svg video audio object embed canvas meter progress select input
    button textarea""".split()
)


def _has_hidden_style(style: str) -> bool:
    declarations = tinycss2.parse_declaration_list(
        style, skip_comments=True, skip_whitespace=True
    )
    for declaration in declarations:
        if declaration.type != "declaration":
            continue
        hidden_value = {"display": "none", "visibility": "hidden"}.get(
            declaration.lower_name
        )
        if hidden_value is None:
            continue
        values = [
            token
            for token in declaration.value
            if token.type not in ("whitespace", "comment")
        ]
        if (
            len(values) == 1
            and values[0].type == "ident"
            and values[0].lower_value == hidden_value
        ):
            return True
    return False


class HtmlBlockExtractor:
    def extract(self, text: str) -> list[str]:
        root = LexborHTMLParser(text).body
        if root is None:
            return []
        blocks: list[str] = []
        current: list[str] = []

        def flush() -> None:
            if current:
                blocks.append("".join(current))
                current.clear()

        def visit(node: LexborNode) -> None:
            child = node.child
            while child is not None:
                tag = child.tag
                if tag == "-text":
                    current.append(child.text(deep=False))
                elif tag in _SKIPPED_TAGS or _is_hidden(child):
                    pass
                elif tag in _BOUNDARY_TAGS:
                    flush()
                elif tag in _BLOCK_TAGS:
                    flush()
                    visit(child)
                    flush()
                elif not tag.startswith("-") and not tag.startswith("_"):
                    visit(child)
                child = child.next

        visit(root)
        flush()
        return [block for block in blocks if block.strip()]


def _is_hidden(node: LexborNode) -> bool:
    attributes = node.attributes
    if "hidden" in attributes:
        return True
    style = attributes.get("style")
    return bool(style and _has_hidden_style(style))


class ExtractorRegistry:
    def __init__(
        self,
        extractors: Mapping[SourceFormat, BlockTextExtractor],
        default: SourceFormat,
    ) -> None:
        if default not in extractors:
            raise ValueError(f"no extractor registered for default format {default!r}")
        self._extractors = dict(extractors)
        self._default = default

    def get(self, source_format: SourceFormat | None) -> BlockTextExtractor:
        return self._extractors.get(source_format or self._default, self._extractors[self._default])

    @classmethod
    def with_defaults(cls, default: SourceFormat = SourceFormat.MARKDOWN) -> ExtractorRegistry:
        return cls(
            {
                SourceFormat.MARKDOWN: MarkdownBlockExtractor(),
                SourceFormat.HTML: HtmlBlockExtractor(),
                SourceFormat.PLAIN: PlainTextBlockExtractor(),
            },
            default,
        )
