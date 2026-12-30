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

from app.config import file_types
from app.exceptions.indexing_exceptions import DocumentProcessingError, IndexingError
from app.exceptions.non_retryable import NonRetryableError
from app.models.blocks import BlocksContainer
from app.modules.parsers import parse_pool
from app.modules.parsers.parse_pool import ParseAbandonedError, ParseWorkerError
from app.modules.parsers.text.capped_text import (
    decode_whole_text,
    decode_whole_text_with_codec,
)
from app.modules.parsers.text.plain_text_parser import (
    plain_text_block,
    plain_text_windows,
)
from app.modules.transformers.block_container_validator import strip_base64_images
from app.services.parsing.interface import (
    NeverTextFileError,
    ParseError,
    ParseErrorCode,
    ParseResult,
    ParserProvider,
)
from app.services.resource_governor.kinds import ParseKind
from app.utils.llm import LLMUnavailableError
from app.utils.user_errors import (
    is_image_partly_read_note,
    is_images_without_address_note,
    is_page_detection_failed_note,
    is_unread_pictures_note,
    is_unreadable_pages_note,
    is_unsupported_content_note,
    unsupported_content_note,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

logger = logging.getLogger(__name__)

INDEXED_AS_TEXT_KEY = "indexed_as_text"
INDEXING_NOTE_KEY = "indexing_note"

# Formats whose files are text in the first place (``msg`` is not, but a stray one is read as text when it decodes),
# taken from the registry: the types the text and structured-data routes parse.
READ_AS_TEXT_ROUTES = frozenset({
    file_types.Route.JSON, file_types.Route.YAML, file_types.Route.HTML, file_types.Route.MSG, file_types.Route.EML,
    file_types.Route.CSV, file_types.Route.TSV, file_types.Route.MD, file_types.Route.MDX, file_types.Route.TXT,
    file_types.Route.CODE,
})
TEXT_FALLBACK_FORMATS = frozenset(ft.format for ft in file_types.FILE_TYPES if ft.route in READ_AS_TEXT_ROUTES and ft.format)

_NOTE_SUFFIX = "so it is indexed as plain text."


def indexed_as_text_note(extension: str) -> str:
    ext = extension.lstrip(".").lower()
    label = f".{ext} file" if ext else "file"
    return f"This {label} could not be read as its type, {_NOTE_SUFFIX}"


def is_text_fallback_note(value: object) -> bool:
    return isinstance(value, str) and value.endswith(_NOTE_SUFFIX)


def is_clearable_parse_note(value: object) -> bool:
    """A note a parse writes about how it read the file, which a later parse that reads it cleanly drops."""
    return (
        is_text_fallback_note(value) or is_unreadable_pages_note(value) or is_page_detection_failed_note(value)
        or is_image_partly_read_note(value) or is_images_without_address_note(value)
        or is_unsupported_content_note(value)
        or is_unread_pictures_note(value)
    )


def take_unsupported_content_note(container: BlocksContainer) -> str | None:
    """The note for content the source's API did not hand over, or None. Clears the marker, which is not stored."""
    source, container.unsupported_content_source = container.unsupported_content_source, None
    return unsupported_content_note(source) if source else None


# What stops a parse without saying anything about the file's content.
_NOT_ABOUT_THE_FILE = (
    ParseWorkerError, ParseAbandonedError, IndexingError, MemoryError, TimeoutError, ConnectionError, OSError,
    KeyboardInterrupt, SystemExit, LLMUnavailableError, NeverTextFileError,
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
    a pool stop, an out-of-memory, a store or I/O error, a model provider that could not serve, or an ``IndexingError``
    (a record gone, a retry) does not.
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


def text_windows(content: bytes) -> list[str] | None:
    """*content* as the pieces plain-text blocks are made of, all of it, or None when it is not text.

    A base64 image inside the text is replaced by a short placeholder (a TEXT block cannot hold one). CPU-bound and
    picklable, so it runs in a parse worker. It returns plain strings, not blocks: the parent unpickles a list of
    strings in one cheap call, where thousands of block objects held its loop for 0.3 s.
    """
    text = decode_whole_text(content)
    if text is None:
        return None
    # In slices at line breaks: the image scan and the splitting are regex and C calls that hold the GIL for as long
    # as one call takes (about 10 ms per MB), so one call over a 64 MB file would stall a loop sharing this process.
    windows: list[str] = []
    for piece in _line_slices(text):
        windows.extend(plain_text_windows(strip_base64_images(piece)))
    return windows


def text_plan(content: bytes) -> bool | None:
    """None when *content* is not text. True when it is UTF-8 (or ASCII), so it can be cut at line breaks and each
    piece read alone with the same result; False for any other encoding. Runs in a worker."""
    decoded = decode_whole_text_with_codec(content)
    return None if decoded is None else decoded[1]


def piece_windows(piece: bytes) -> list[str]:
    """The windows of one line-aligned piece of a UTF-8 file already known to be text. Runs in a worker."""
    windows: list[str] = []
    for part in _line_slices(piece.decode("utf-8", errors="replace")):
        windows.extend(plain_text_windows(strip_base64_images(part)))
    return windows


def _byte_pieces(content: bytes) -> Iterator[bytes]:
    """*content* in pieces of about ``_PIECE_BYTES``, each ending after a line break where one is near."""
    start, size = 0, len(content)
    while start < size:
        end = content.find(b"\n", start + _PIECE_BYTES)
        end = size if end < 0 else end + 1
        yield content[start:end]
        start = end


def text_blocks(content: bytes) -> BlocksContainer | None:
    """The blocks of ``text_windows`` (for a caller that wants them in one go)."""
    windows = text_windows(content)
    return None if windows is None else BlocksContainer(blocks=[plain_text_block(i, w) for i, w in enumerate(windows)])


_SLICE_CHARS = 1024 * 1024
# What one worker job returns to the parent: unpickling a result holds the parent's GIL for about 0.7 ms per MB, so a
# 64 MB result in one piece paused its event loop for 70 ms and in pieces of 8 MB it pauses it for about 6 ms.
_PIECE_BYTES = 8 * 1024 * 1024
_BLOCKS_PER_TURN = 256


def _line_slices(text: str) -> Iterator[str]:
    """*text* in pieces of about ``_SLICE_CHARS``, each ending at a line break where one is near."""
    start, size = 0, len(text)
    while start < size:
        end = text.find("\n", start + _SLICE_CHARS)
        end = size if end < 0 else end + 1
        yield text[start:end]
        start = end


def decoded_text(content: bytes) -> str | None:
    """*content* decoded as text with base64 images left out, or None when it is not text (picklable, for a worker)."""
    text = decode_whole_text(content)
    return None if text is None else strip_base64_images(text)


async def _in_worker(fn: Callable[..., Any], content: bytes, label: str) -> Any:  # noqa: ANN401
    """``fn(content)`` in a parse worker process, charged by the file's size. The parsing service always has a pool;
    where there is none (a test, a process without a governor) the pool runs it in a thread."""
    return await parse_pool.submit(fn, content, label=label, size=len(content), kind=ParseKind.TEXT)


async def read_text(content: bytes, label: str) -> str | None:
    """*content* as text with base64 images left out, decoded off the event loop, or None when it is not text."""
    return await _in_worker(decoded_text, content, label)


async def _windows_of(content: bytes, label: str) -> list[str] | None:
    """The text windows of *content*: one worker job for a small file, one per piece of a large UTF-8 one."""
    if len(content) <= _PIECE_BYTES:
        return await _in_worker(text_windows, content, label)
    plan = await _in_worker(text_plan, content, label)
    if plan is None:
        return None
    if not plan:
        return await _in_worker(text_windows, content, label)
    windows: list[str] = []
    for piece in _byte_pieces(content):
        windows.extend(await _in_worker(piece_windows, piece, label))
    return windows


async def read_as_text(
    content: bytes, record_name: str, *, fmt: str, extension: str, provider: ParserProvider, rejection: BaseException,
) -> ParseResult | None:
    """The plain-text reading of *content*, or None when it is not text.

    Decoding, scanning and splitting a file is CPU work and allocates the blocks (a collection of the generational GC
    can pause a thread of the same process for 0.3 s), so it always runs in a parse worker, never on the event loop.
    """
    windows = await _windows_of(content, record_name)
    if windows is None:
        return None
    # The block objects are made here in chunks, giving the loop back between them.
    blocks = []
    for start in range(0, len(windows), _BLOCKS_PER_TURN):
        blocks.extend(plain_text_block(start + i, w) for i, w in enumerate(windows[start:start + _BLOCKS_PER_TURN]))
        await asyncio.sleep(0)
    container = BlocksContainer(blocks=blocks)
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
