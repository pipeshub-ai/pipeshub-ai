"""A file a typed parser rejects, indexed as the plain text it is.

Source trees hold files that are named for a format and are not quite it: JSON with a stray token,
HTML a parser chokes on, a ten-byte ``.msg`` of prose. For search they are readable text, so when the
bytes are text the record is indexed that way, whole, with a note saying so, instead of ending FAILED.
Bytes that are not text keep the typed parser's own error.

Only a parser's own rejection of the file's content counts. A parse worker that timed out, was killed,
could not start or was shut down, a MemoryError, a cancelled or timed-out call and the like say nothing
about the file and keep the answers they always had (a retry, or the worker's verdict).
"""
from __future__ import annotations

import asyncio
import logging
import threading
from collections import Counter
from typing import TYPE_CHECKING, Any

from app.exceptions.indexing_exceptions import DocumentProcessingError, IndexingError
from app.exceptions.non_retryable import NonRetryableError
from app.models.blocks import BlocksContainer
from app.modules.parsers import parse_pool
from app.modules.parsers.parse_pool import ParseAbandonedError, ParseWorkerError
from app.modules.parsers.text.capped_text import decode_whole_text
from app.modules.parsers.text.plain_text_parser import plain_text_to_blocks
from app.modules.transformers.block_container_validator import strip_base64_images
from app.services.parsing.interface import (
    ParseError,
    ParseErrorCode,
    ParseResult,
    ParserProvider,
)
from app.services.resource_governor.kinds import ParseKind

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)

INDEXED_AS_TEXT_KEY = "indexed_as_text"
INDEXING_NOTE_KEY = "indexing_note"

# Formats whose files are text in the first place (``msg`` is not, but a stray one is read as text when it decodes).
TEXT_FALLBACK_FORMATS = frozenset({"json", "yaml", "html", "msg", "csv", "tsv", "md", "mdx", "txt", "code"})

_NOTE_SUFFIX = "so it is indexed as plain text."


def indexed_as_text_note(extension: str) -> str:
    ext = extension.lstrip(".").lower()
    label = f".{ext} file" if ext else "file"
    return f"This {label} could not be read as its type, {_NOTE_SUFFIX}"


def is_text_fallback_note(value: object) -> bool:
    return isinstance(value, str) and value.endswith(_NOTE_SUFFIX)


# What stops a parse without saying anything about the file's content.
_NOT_ABOUT_THE_FILE = (
    ParseWorkerError, ParseAbandonedError, IndexingError, MemoryError, TimeoutError, ConnectionError, OSError,
    KeyboardInterrupt, SystemExit,
)


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and all(current is not s for s in seen) and len(seen) < 20:
        seen.append(current)
        current = current.__cause__ or current.__context__
    return seen


def is_content_rejection(exc: BaseException, *, never: tuple[type[BaseException], ...] = ()) -> bool:
    """Whether *exc* is a parser refusing the file's content (and so the bytes may be read as text).

    A ParseError counts only as PARSE_FAILED with no parse-worker fact; anything in its cause chain that is
    a pool stop, an out-of-memory, a store or I/O error, or an ``IndexingError`` (a record gone, a retry) does not.
    """
    for e in _chain(exc):
        # A plain DocumentProcessingError is a reader refusing the content (Docling's "Failed to parse ..."); its
        # subclasses (password, no model, rate limit) and every other IndexingError are verdicts or stops.
        if type(e) is DocumentProcessingError:
            continue
        if isinstance(e, (*_NOT_ABOUT_THE_FILE, *never)) or (isinstance(e, ParseError) and "parse_worker" in (e.details or {})):
            return False
        if isinstance(e, NonRetryableError) and not isinstance(e, ParseError):
            return False  # a deliberate stop (a model call refused for good), not a verdict on the bytes
    if isinstance(exc, ParseError):
        return exc.code is ParseErrorCode.PARSE_FAILED
    return isinstance(exc, Exception)


_lock = threading.Lock()
_parses: Counter[str] = Counter()
_fallbacks: Counter[str] = Counter()


def note_parse(fmt: str | None) -> None:
    """One parse of a format that can fall back, whatever its outcome (the rate's denominator)."""
    if fmt in TEXT_FALLBACK_FORMATS:
        with _lock:
            _parses[str(fmt)] += 1


def text_fallback_stats() -> dict[str, Any]:
    """Parses by format and fallbacks by ``format/extension``, for the health endpoint and tests."""
    with _lock:
        return {"parses": dict(_parses), "fallbacks": dict(_fallbacks)}


def record_text_fallback(fmt: str, extension: str, rejection: BaseException) -> None:
    with _lock:
        _fallbacks[f"{fmt}/{extension}"] += 1
        count = _fallbacks[f"{fmt}/{extension}"]
        total = sum(n for k, n in _fallbacks.items() if k.split("/", 1)[0] == fmt)
        parses = max(_parses[fmt], total)
    logger.warning(
        "parse.text_fallback format=%s extension=%s rejected_by=%s count=%d rate=%.4f",
        fmt, extension, type(rejection).__name__, count, total / parses,
    )


def text_blocks(content: bytes) -> BlocksContainer | None:
    """*content* as plain-text blocks, all of it, or None when it is not text.

    A base64 image inside the text is replaced by a short placeholder (a TEXT block cannot hold one). CPU-bound and
    picklable, so it can run in a parse worker.
    """
    text = decode_whole_text(content)
    if text is None:
        return None
    # In slices at line breaks: the image scan and the splitting are regex and C calls that hold the GIL for as long
    # as one call takes (about 10 ms per MB), so one call over a 64 MB file would stall a loop sharing this process.
    blocks = []
    for piece in _line_slices(text):
        for block in plain_text_to_blocks(strip_base64_images(piece)).blocks:
            block.index = len(blocks)
            blocks.append(block)
    return BlocksContainer(blocks=blocks)


_SLICE_CHARS = 1024 * 1024


def _line_slices(text: str) -> Iterator[str]:
    """*text* in pieces of about ``_SLICE_CHARS``, each ending at a line break where one is near."""
    start, size = 0, len(text)
    while start < size:
        end = text.find("\n", start + _SLICE_CHARS)
        end = size if end < 0 else end + 1
        yield text[start:end]
        start = end


async def read_as_text(
    content: bytes, record_name: str, *, fmt: str, extension: str, provider: ParserProvider, rejection: BaseException,
) -> ParseResult | None:
    """The plain-text reading of *content*, or None when it is not text.

    Decoding, scanning and splitting a large file is CPU work: past the pool's threshold it runs in a parse worker
    charged by the file's size (as the other text readers are), else in a thread, never on the event loop.
    """
    if parse_pool.should_offload(len(content)):
        container = await parse_pool.submit(
            text_blocks, content, label=record_name, size=len(content), kind=ParseKind.TEXT,
        )
    else:
        container = await asyncio.to_thread(text_blocks, content)
    if container is None:
        return None
    record_text_fallback(fmt, extension, rejection)
    return ParseResult(
        block_container=container,
        provider_used=provider,
        metadata={
            "record_name": record_name,
            INDEXED_AS_TEXT_KEY: True,
            INDEXING_NOTE_KEY: indexed_as_text_note(extension),
            "text_fallback_after": type(rejection).__name__,
        },
    )
