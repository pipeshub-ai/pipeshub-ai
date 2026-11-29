"""A file a typed parser rejects, indexed as the plain text it is.

Source trees hold files that are named for a format and are not quite it: JSON with a stray token,
HTML a parser chokes on, a ten-byte ``.msg`` of prose. For search they are readable text, so when the
bytes decode as text the record is indexed that way, with a note saying so, instead of ending FAILED.
Bytes that are not text keep the typed parser's own error.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.services.parsing.interface import ParseError, ParseErrorCode, ParseResult, ParserProvider

if TYPE_CHECKING:
    from app.services.parsing.registry import ParserRegistry

INDEXED_AS_TEXT_KEY = "indexed_as_text"
INDEXING_NOTE_KEY = "indexing_note"

# Formats whose files are text in the first place (``msg`` is not, but a stray one is read as text when it decodes).
TEXT_FALLBACK_FORMATS = frozenset({"json", "yaml", "html", "msg", "csv", "tsv", "md", "mdx", "txt", "code"})
_PLAIN_TEXT_FORMAT = "log"


_NOTE_SUFFIX = "so it is indexed as plain text."


def indexed_as_text_note(extension: str) -> str:
    ext = extension.lstrip(".").lower()
    label = f".{ext} file" if ext else "file"
    return f"This {label} could not be read as its type, {_NOTE_SUFFIX}"


def is_text_fallback_note(value: object) -> bool:
    return isinstance(value, str) and value.endswith(_NOTE_SUFFIX)


async def parse_as_text(
    registry: ParserRegistry,
    content: bytes,
    record_name: str,
    config: dict[str, Any],
    *,
    extension: str,
    provider: ParserProvider,
    rejection: BaseException,
) -> ParseResult | None:
    """The plain-text reading of *content*, or None when it is not text (or has no text reader)."""
    try:
        reader = registry.resolve("", _PLAIN_TEXT_FORMAT, provider)
    except ParseError:
        return None
    try:
        result = await reader.parse(content, record_name, config)
    except ParseError as exc:
        if exc.code in (ParseErrorCode.UNSUPPORTED_FORMAT, ParseErrorCode.PARSE_FAILED):
            return None  # binary: the typed parser's error is the better reason
        raise
    result.metadata = {
        **result.metadata,
        INDEXED_AS_TEXT_KEY: True,
        INDEXING_NOTE_KEY: indexed_as_text_note(extension),
        "text_fallback_after": type(rejection).__name__,
    }
    if result.provider_used is None:
        result.provider_used = provider
    return result
