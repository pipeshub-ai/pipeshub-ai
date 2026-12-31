"""Plain text (logs, configuration files) as text blocks, with no markup read into it.

A ``#`` comment in a .cfg or a ``*`` in a log line is text, not a heading or a list, so these
files are not read as Markdown. Lines are grouped into windows cut at line breaks, so a block
holds whole lines and the citation points at the lines that matched.
"""
from __future__ import annotations

from typing import Any

from app.models.blocks import (
    Block,
    BlocksContainer,
    BlockType,
    CitationMetadata,
    DataFormat,
)
from app.services.parsing.interface import ParseResult

WINDOW_CHARS = 4_000


def _split_line(line: str) -> list[str]:
    """A line longer than a window, cut at the last space before each window's end when there is one."""
    parts: list[str] = []
    start, end = 0, len(line)
    # Offsets into the line, not a shrinking copy of it: a 5 MiB line with no spaces would
    # otherwise copy gigabytes.
    while end - start > WINDOW_CHARS:
        cut = line.rfind(" ", start, start + WINDOW_CHARS)
        cut = cut + 1 if cut > start else start + WINDOW_CHARS
        parts.append(line[start:cut])
        start = cut
    if start < end:
        parts.append(line[start:])
    return parts


def _has_text(line: str) -> bool:
    """Whether a line holds anything but whitespace; it scans the whole line, so it is asked once per line."""
    return bool(line.strip())


def _numbered_windows(text: str) -> list[tuple[int, str]]:
    """``(line number of its first line, window)`` pieces of *text*: whole lines, each at most ``WINDOW_CHARS``.

    Lines are the ones an editor shows: cut at ``\n`` only, so a form feed or a Unicode line separator inside
    a line does not shift the numbers after it. A window keeps its lines verbatim; only the line break at
    its two ends is dropped, and a window of blank lines is dropped.
    """
    out: list[tuple[int, str]] = []
    current: list[str] = []
    size = 0
    first = 1
    of_text_line = False  # a piece of a line that has text elsewhere: its whitespace is the line's indentation

    def flush() -> None:
        nonlocal size, of_text_line
        if current:
            joined = "".join(current)
            lead = len(joined) - len(joined.lstrip("\n"))
            body = joined.strip("\n")  # a line keeps its own "\r": only the break between windows goes
            if body.strip() or (of_text_line and body):
                out.append((first + joined[:lead].count("\n"), body))
        current.clear()
        size = 0
        of_text_line = False

    lines = text.split("\n")
    last = len(lines) - 1
    for number, line in enumerate(lines, start=1):
        whole = line + "\n" if number - 1 < last else line  # the break goes with the line it ends
        line_has_text = _has_text(line)  # once per line: every piece of a line shares it
        for piece in _split_line(whole) if len(whole) > WINDOW_CHARS else [whole]:
            if current and size + len(piece) > WINDOW_CHARS:
                flush()
            if not current:
                first = number
            current.append(piece)
            size += len(piece)
            of_text_line = of_text_line or line_has_text
    flush()
    return out


def _windows(text: str) -> list[str]:
    return [window for _line, window in _numbered_windows(text)]


def plain_text_windows(text: str) -> list[str]:
    """*text* cut into the pieces ``plain_text_to_blocks`` makes blocks of: whole lines, each at most ``WINDOW_CHARS``."""
    return _windows(text)


def plain_text_block(
    index: int, window: str, line_number: int | None = None, data_format: DataFormat = DataFormat.TXT,
) -> Block:
    """A TEXT block of *window*; ``line_number`` is where its first line sits in the file, so lines can be read back by number."""
    return Block(
        index=index, type=BlockType.TEXT, format=data_format, data=window,
        citation_metadata=CitationMetadata(line_number=line_number) if line_number else None,
    )


def plain_text_to_blocks(text: str, data_format: DataFormat = DataFormat.TXT) -> BlocksContainer:
    """*text* as TEXT blocks of whole lines, each at most ``WINDOW_CHARS`` characters.

    A repository's source lines pass ``DataFormat.CODE``: the vector store then packs their lines into pieces instead
    of splitting them into sentences, which cuts code and data at every line (one point per line). Positional, as
    ``parse_pool.submit`` forwards positional arguments only.
    """
    return BlocksContainer(
        blocks=[
            plain_text_block(i, window, line, data_format) for i, (line, window) in enumerate(_numbered_windows(text))
        ]
    )


def holds_plain_lines(container: BlocksContainer, data_format: DataFormat) -> bool:
    """Whether *container* is what ``plain_text_to_blocks`` makes: no reader of a richer format leaves blocks like it."""
    return bool(container.blocks) and not container.block_groups and all(
        b.type == BlockType.TEXT and b.sub_type is None and b.format == data_format for b in container.blocks)


class PlainTextParser:
    """The parsing service's parser for .log and .cfg: capped, decoded and split into lines."""

    async def parse(self, content: bytes, record_name: str, config: dict[str, Any] | None = None) -> ParseResult:
        from app.modules.parsers import parse_pool
        from app.modules.parsers.text.capped_text import BinaryFile, prepare_capped_text
        from app.services.parsing.interface import UnsupportedFormatError
        from app.services.resource_governor.kinds import ParseKind
        from app.utils.user_errors import binary_text_file

        extension = record_name.rsplit(".", 1)[-1].lower() if "." in record_name else "txt"
        prepared = prepare_capped_text(content)
        if isinstance(prepared, BinaryFile):
            raise UnsupportedFormatError(extension, binary_text_file(extension))
        text = prepared.text
        if parse_pool.should_offload(len(text)):
            container = await parse_pool.submit(
                plain_text_to_blocks, text, label=record_name, size=len(text), kind=ParseKind.TEXT
            )
        else:
            container = plain_text_to_blocks(text)
        return ParseResult(block_container=container, metadata={"record_name": record_name})

    def supported_formats(self) -> list[str]:
        return ["log", "cfg"]
