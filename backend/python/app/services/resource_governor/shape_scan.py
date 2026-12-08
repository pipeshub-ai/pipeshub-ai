"""The whole-file density of a spooled text record, counted in a worker thread.

The density is what ``shape_estimate`` turns into a memory estimate: csv, newlines per byte; html, ``<``; json,
``:`` plus a quarter of the ``[`` (``JSON_BRACKET_WEIGHT``); md and txt, newlines plus twice the list starts, per byte (docs/parse-memory-estimate.md, "Text readers"; every list marker counts as the ``- ``
of the measured corpora does, see ``list_starts``). It is counted over the
file the download wrote, in pieces, before the parse reads it, and never refuses on its own: any failure gives
``density=None`` and a reason, which the estimate reads as "use the dense end, do not refuse".
"""
from __future__ import annotations

import asyncio
import codecs
import logging
import threading
import time
from dataclasses import dataclass
from typing import Final

from app.services.resource_governor.shape_estimate import DENSITY_BYTES, table_reader

_logger = logging.getLogger(__name__)

PIECE_BYTES: Final = 4 * 2**20
# A scan takes under a second for 190 MiB (docs/parse-memory-estimate.md, "Margin and refusal"). One still running
# after this is abandoned between two pieces: the record is estimated at the dense end and never refused on it.
SCAN_TIMEOUT_SECONDS: Final = 10.0

_reported: set[str] = set()

# Governors whose sampling loop is running in this process: only a reservation made by one reads a density, so
# without one the scan is skipped (it would be work nobody reads).
_governors_running = 0
_running_lock = threading.Lock()


def governor_started() -> None:
    global _governors_running  # noqa: PLW0603
    with _running_lock:
        _governors_running += 1


def governor_stopped() -> None:
    global _governors_running  # noqa: PLW0603
    with _running_lock:
        _governors_running = max(0, _governors_running - 1)


def wanted() -> bool:
    """Whether a governor is running here, so a spooled record's reservation would use its density."""
    return _governors_running > 0


@dataclass(frozen=True)
class ScanResult:
    density: float | None
    reason: str | None = None  # why there is no density: "encoding", "timeout", "numpy", "error", "unsupported"


# A list marker is `-`, `*` or `+`, or 1 to 9 digits and `.` or `)`, then a space, at the start of a line after at most
# this many spaces or tabs of indentation (nested lists). Tail bytes carried between pieces: the longest marker with
# its indentation, and the newline before it, fit in it.
INDENT_MAX: Final = 32
TAIL_BYTES: Final = 64


def list_starts(np, a, n_tail: int, *, file_start: bool) -> tuple[int, int]:  # noqa: ANN001
    """``(newlines, list markers)`` of *a* counted for its new part: newlines at an index of *n_tail* or more, and
    markers whose terminating space is at such an index (the earlier ones were counted with the piece before).

    Only line starts are looked at, so the work follows the number of lines, not of bytes: each start is
    advanced over at most ``INDENT_MAX`` spaces or tabs, then checked for a bullet or a digit run and its closer.
    """
    n = len(a)
    newlines = np.flatnonzero(a == 10)
    new_newlines = int(np.count_nonzero(newlines >= n_tail))
    starts = newlines + 1
    starts = starts[starts < n]
    if file_start and n:
        starts = np.concatenate((np.zeros(1, dtype=starts.dtype), starts))
    count = 0
    pos = starts
    for _ in range(INDENT_MAX + 1):
        if not len(pos):
            break
        byte = a[pos]
        indent = (byte == 32) | (byte == 9)
        bullet = ((byte == 45) | (byte == 42) | (byte == 43)) & (pos + 1 < n)
        hit = pos[bullet]
        count += int(np.count_nonzero((a[hit + 1] == 32) & (hit + 1 >= n_tail)))
        digits = pos[(byte >= 48) & (byte <= 57)]
        if len(digits):
            count += _ordered(np, a, digits, n_tail)
        pos = pos[indent] + 1
        pos = pos[pos < n]
    return new_newlines, count


def _ordered(np, a, first, n_tail: int) -> int:  # noqa: ANN001
    """Of the digit runs starting at *first*: those of 1 to 9 digits, then `.` or `)`, then a space."""
    n = len(a)
    at = first + 1  # the byte after the first digit
    total = 0
    for _digits in range(1, 10):
        at = at[at + 1 < n]
        byte = a[at]
        # Closed here: `.` or `)` and a space after it, one more digit per turn.
        closed = ((byte == 46) | (byte == 41)) & (a[at + 1] == 32) & (at + 1 >= n_tail)
        total += int(np.count_nonzero(closed))
        at = at[(byte >= 48) & (byte <= 57)] + 1  # one more digit: the run goes on
        if not len(at):
            break
    return total


def _count_md(np, data: bytes, n_tail: int, *, file_start: bool) -> int:  # noqa: ANN001
    """Newlines of the new part of *data* plus twice its list starts."""
    newlines, markers = list_starts(np, np.frombuffer(data, np.uint8), n_tail, file_start=file_start)
    return newlines + 2 * markers


def scan_file(path: str, reader: str, *, timeout: float = SCAN_TIMEOUT_SECONDS) -> ScanResult:
    """Density of the file at *path* for *reader* (``csv``, ``html``, ``json``, ``md`` or ``txt``). Blocking: call it
    in a thread."""
    key = table_reader(reader)
    if key not in DENSITY_BYTES:
        return ScanResult(None, "unsupported")
    np = None
    if key == "md":
        try:
            import numpy as np
        except ImportError:
            return ScanResult(None, "numpy")
    counted = DENSITY_BYTES[key]
    deadline = time.monotonic() + timeout
    decoder = codecs.getincrementaldecoder("utf-8")()
    count: float = 0
    total = 0
    tail = b""
    try:
        with open(path, "rb") as fh:
            while True:
                piece = fh.read(PIECE_BYTES)
                if not piece:
                    break
                if time.monotonic() > deadline:
                    return ScanResult(None, "timeout")
                total += len(piece)
                try:
                    # ASCII needs no decoding while no multi-byte character is pending.
                    if not (piece.isascii() and not decoder.getstate()[0]):
                        decoder.decode(piece)
                except UnicodeDecodeError:
                    return ScanResult(None, "encoding")
                if key == "md":
                    # Two bytes carried over so a list start across two pieces is seen once; the carried
                    # bytes' newlines were counted with the piece before.
                    data = tail + piece
                    count += _count_md(np, data, len(tail), file_start=len(data) == total)
                    tail = data[-TAIL_BYTES:]
                else:
                    count += sum(weight * piece.count(needle) for needle, weight in counted)
        try:
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return ScanResult(None, "encoding")
    except OSError:
        return ScanResult(None, "error")
    return ScanResult(0.0 if total == 0 else count / total)


async def scan_spool(path: str, reader: str, *, timeout: float = SCAN_TIMEOUT_SECONDS) -> ScanResult:
    """``scan_file`` in a worker thread; a failure is logged once per reason and returned, never raised."""
    try:
        result = await asyncio.to_thread(scan_file, path, reader, timeout=timeout)
    except Exception:
        result = ScanResult(None, "error")
    if result.reason not in (None, "unsupported") and result.reason not in _reported:
        _reported.add(result.reason)
        # ``cause``, not ``reason``: a ``reason`` key is what the wait-reason inventory reads as a record's reason.
        _logger.warning("shape_scan.unavailable", extra={"cause": result.reason, "reader": reader})
    return result
