"""Whether a stored block is a heading, and its level.

A heading block may carry ``sub_type`` heading, a stored ``heading_level``, or, in Markdown
text, only its ``#`` mark. Every reader that judges headings asks here, so any of the three
is read as a heading the same way everywhere, whichever parser wrote the block.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from app.models.blocks import BlockSubType, BlockType

# One Markdown heading line and nothing else, e.g. "## Setup".
MARKDOWN_HEADING = re.compile(r"#{1,6}[ \t]+\S[^\n]*")


def _field(block: object, name: str) -> object:
    if isinstance(block, Mapping):
        return block.get(name)
    return getattr(block, name, None)


def stored_heading_level(block: object) -> int | None:
    """The ``heading_level`` its parser stored on a block (a stored dict or a ``Block``), else None."""
    level = _field(block, "heading_level")
    return level if isinstance(level, int) and not isinstance(level, bool) else None


def markdown_heading_level(text: str) -> int | None:
    """The level of a one-line Markdown heading ("## Setup" is 2), else None."""
    stripped = text.strip()
    if MARKDOWN_HEADING.fullmatch(stripped) is None:
        return None
    return len(stripped) - len(stripped.lstrip("#"))


def is_heading_block(block: object, text: str | None = None) -> bool:
    """A heading by its sub-type or its stored level; with *text*, also a text block that is one Markdown heading line."""
    if _field(block, "sub_type") == BlockSubType.HEADING.value or stored_heading_level(block) is not None:
        return True
    # "# configuration" in a code block is a comment, not a heading.
    return text is not None and _field(block, "type") == BlockType.TEXT.value and markdown_heading_level(text) is not None


def heading_level(block: object, text: str) -> int | None:
    """A heading's level: the one its parser stored, else its Markdown mark."""
    level = stored_heading_level(block)
    return level if level is not None else markdown_heading_level(text)


def hit_sub_type(block: object) -> object:
    """The sub-type a search hit carries for its block: heading for any stored heading, else the parser's own."""
    if is_heading_block(block):
        return BlockSubType.HEADING.value
    return _field(block, "sub_type") or None
