import asyncio
import re
from bisect import bisect_left
from collections.abc import Callable
from typing import Any

from app.modules.parsers.markdown.markdown_parser import MarkdownParser
from app.modules.parsers.text_decoding import decode_text
from app.services.parsing.interface import ParseResult

from app.exceptions.indexing_exceptions import DocumentProcessingError


_OPENING = re.compile(r'<([A-Za-z][A-Za-z0-9]*)')
_CLOSING = re.compile(r'</([A-Za-z][A-Za-z0-9]*)>')
_ACCORDION = re.compile(r'<Accordion\s+title=[\'"]')
_TITLE_END = re.compile(r'[\'"]\s*>')

# The tags are matched by scanning forwards once. A pattern like `<(tag)[^>]*>.*?</\\1>` reads to the end of the file for
# every tag that is never closed, so a small file of them would hold the process for minutes.


def _accordion_titles(text: str) -> str:
    """Each `<Accordion title="…">…</Accordion>` as a heading and its text."""
    parts, at = [], 0
    title_end: re.Match[str] | None = None
    close = -1
    for opener in _ACCORDION.finditer(text):
        if opener.start() < at:
            continue
        if title_end is None or title_end.start() <= opener.end():
            title_end = _TITLE_END.search(text, opener.end() + 1)
        if title_end is None:
            break
        if close < title_end.end():
            close = text.find("</Accordion>", title_end.end())
        if close < 0:
            break
        title, inner = text[opener.end():title_end.start()], text[title_end.end():close]
        parts += [text[at:opener.start()], f"\n\n### {title}\n\n{inner.strip()}\n"]
        at = close + len("</Accordion>")
    return "".join([*parts, text[at:]])


def _replace_blocks(text: str, block_text: Callable[[str, str], str]) -> str:
    """Each `<Tag …>…</Tag>`, up to the first closing tag of its name, replaced by *block_text*(tag, inner text)."""
    closing: dict[str, list[tuple[int, int]]] = {}
    for match in _CLOSING.finditer(text):
        closing.setdefault(match.group(1), []).append(match.span())
    parts, at, gt = [], 0, -1
    for opener in _OPENING.finditer(text):
        if opener.start() < at:
            continue
        if gt < opener.end():
            gt = text.find(">", opener.end())
        if gt < 0:
            break
        ends = closing.get(opener.group(1), [])
        n = bisect_left(ends, (gt + 1, 0))
        if n == len(ends):
            continue
        start, end = ends[n]
        parts += [text[at:opener.start()], block_text(opener.group(1), text[gt + 1:start])]
        at = end
    return "".join([*parts, text[at:]])


def _drop_self_closing(text: str) -> str:
    """The text without its `<Tag … />`."""
    parts, at, gt = [], 0, -1
    for opener in _OPENING.finditer(text):
        if opener.start() < at:
            continue
        if gt < opener.end():
            gt = text.find(">", opener.end())
        if gt < 0:
            break
        if text[gt - 1] == "/":
            parts.append(text[at:opener.start()])
            at = gt + 1
    return "".join([*parts, text[at:]])


class MDXParser:
    """Parser for MDX files to convert them to regular Markdown"""

    def __init__(self, md_parser) -> None:
        # Tags to preserve with special handling
        self.allowed_tags = ['CodeGroup', 'Info', 'AccordionGroup', 'Accordion']
        self.md_parser = md_parser
        self.orphan_closing_tag_pattern = r'</[A-Za-z][A-Za-z0-9]*>'
        self.extra_newlines_pattern = r'\n\s*\n'

    def _block_text(self, tag: str, inner: str) -> str:
        """What a `<Tag>…</Tag>` block becomes: its text for a tag that is kept, else nothing."""
        if tag not in self.allowed_tags:
            return ''
        inner = inner.strip()
        if tag == "Info":
            return f"\n\n> **Note:**\n>\n> {inner}\n"
        if tag in ("CodeGroup", "AccordionGroup"):
            return f"\n\n{inner}\n"
        return inner

    def convert_mdx_to_md(self, binary_content: bytes) -> bytes:
        try:
            content = decode_text(binary_content)

            content = _accordion_titles(content)
            content = _replace_blocks(content, self._block_text)
            # What is left: self-closing tags, and closing tags without an opening one.
            content = _drop_self_closing(content)
            content = re.sub(self.orphan_closing_tag_pattern, '', content)

            # Step 4: Clean up excess whitespace
            content = re.sub(self.extra_newlines_pattern, '\n\n', content)

            return content.strip().encode('utf-8')

        except Exception as e:
            raise DocumentProcessingError(
                f"Error converting MDX to Markdown: {str(e)}",
                details={"error": str(e)},
            ) from e

    async def parse(self, content: bytes, record_name: str, config: dict[str, Any] | None = None) -> ParseResult:
        md_bytes = await asyncio.to_thread(self.convert_mdx_to_md, content)
        return await self.md_parser.parse(md_bytes, record_name, config)

