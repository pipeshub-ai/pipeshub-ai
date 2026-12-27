"""What a spooled record's parse holds in memory, from its size and the shape of its content.

The record reservation used to be ``size x 4`` whatever the file held. Measured, a text file's parse memory moves
by an order of magnitude with its content (one CSV of 190 MiB needs 1.6 GiB, another of the same size more than the
machine has), but it follows one number closely: how many parse units the file has per byte (its *density*).
This module keeps that measured relation in one place, as data, and turns ``(reader, size, density)`` into two
figures: what to **reserve** (with a margin, for admission) and the **unmargined estimate** (what the parse is
expected to need, for the refusal of a file no installation of this size can parse).

Everything here is pure: no I/O, no clock, no environment. The scan that measures the density is
``shape_scan``; the wiring into the governor's reservation is in ``consumer_concurrency.reserve_record_memory``.

Every figure is MiB of the parse's whole process tree per MiB of file, cold-inclusive (a process's first record is
covered), and comes from the measurements in ``docs/parse-memory-estimate.md``: "Text readers" for the density
definitions and the piecewise rows, "Binary readers" for the per-type rows, "Margin and refusal" and "Held-out and
mixed shapes" for the margin, the refusal lines and the 190 MiB shapes that complete or are killed.

A figure that changes needs a new measurement: ``tests/unit/services/resource_governor/test_shape_estimate.py``
pins every row and the readers they apply to.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Final

from app.config.file_types import Route
from app.exceptions.non_retryable import NonRetryableError

MIB: Final = 2**20

# The reservation is the estimate times this: no measured point exceeded the margined line (docs/parse-memory-estimate.md,
# "Margin and refusal"). The refusal does not use it: a file whose true peak fits must not be refused for the margin.
MARGIN: Final = 1.25


class Basis(enum.Enum):
    """How a text record's density is known."""

    SCANNED = "scanned"  # the whole file was counted
    SIZE_ONLY = "size_only"  # before the download: the reader's median-shape row, not the dense end
    DENSE_END = "dense_end"  # the scan failed, timed out or the text is not UTF-8: the last row, never refused on


class Column(enum.Enum):
    """Whose memory the figure counts."""

    TREE = "tree"  # the parent and its workers
    PARENT = "parent"  # the parent only: the lane charge covers the workers


@dataclass(frozen=True)
class TextRow:
    """One text reader, one column. Slopes and intercepts are unmargined MiB (per MiB of file)."""

    intercept_mib: float
    # (density, slope) in rising density: the running maximum through the measured shapes' slopes ("Text readers").
    breakpoints: tuple[tuple[float, float], ...]
    # Beyond the last breakpoint the slope is max(last, a + b x density): a file denser than any measured would otherwise be
    # estimated at the last row while the fitted line keeps rising ("Text readers").
    line_a: float
    line_b: float


@dataclass(frozen=True)
class BinaryRow:
    """A binary reader: ``max(floor, base + slope x size)`` MiB, unmargined, first record of a process, file spooled ("Binary readers")."""

    floor_mib: float
    base_mib: float
    slope: float


# --- Text readers, tree column: the parent and its workers, cold-inclusive ("Text readers"). ---
_TREE: Final[dict[str, TextRow]] = {
    # density = newlines per byte
    Route.CSV: TextRow(
        36.0,
        ((0.0013, 8.4), (0.0089, 33.8), (0.0148, 58.4), (0.0235, 93.0), (0.0312, 131.1)),
        3.00, 4098.0,
    ),
    # density = '<' per byte
    Route.HTML: TextRow(
        30.0,
        ((0.0108, 14.9), (0.0363, 39.1), (0.0464, 42.7), (0.1213, 113.6), (0.1604, 132.9)),
        14.99, 813.0,
    ),
    # density = (newlines + 2 x list starts) per byte
    Route.MD: TextRow(
        50.0,
        ((0.0037, 17.3), (0.0312, 68.7), (0.0321, 68.7), (0.0474, 75.5), (0.0946, 133.1), (0.1949, 270.0)),
        33.89, 1211.0,
    ),
    # density = (':' + JSON_BRACKET_WEIGHT x '[') per byte. Fitted on the five original fit shapes and the four list shapes
    # measured in docs/parse-memory-estimate.md, "JSON lists" (cells, fit and the sweep of w).
    Route.JSON: TextRow(
        11.0,
        (
            (0.0, 15.6), (0.0024, 15.6), (0.0042, 15.6), (0.0215, 22.9), (0.0313, 30.5), (0.0625, 57.0),
            (0.0755, 57.0), (0.0833, 71.6), (0.1538, 140.8),
        ),
        17.76, 800.1,
    ),
}

# --- Text readers, parent column ("Text readers", "Parent column"). Used for admission only, and only
# where lane admission charges the workers. ---
_PARENT: Final[dict[str, TextRow]] = {
    Route.CSV: TextRow(
        3.0,
        ((0.0013, 4.3), (0.0089, 29.4), (0.0148, 37.3), (0.0235, 79.5), (0.0312, 90.9)),
        8.70, 3018.0,
    ),
    Route.HTML: TextRow(
        11.0,
        ((0.0108, 14.9), (0.0363, 36.2), (0.0464, 43.4), (0.1213, 114.1), (0.1604, 133.4)),
        14.33, 823.0,
    ),
    # json's parent equals its tree (its blocks live in the parent); not measured again for the list shapes.
    Route.JSON: _TREE[Route.JSON],
}

# No md parent row: its parent fit is poor (r2 0.774, table ends at density 0.0946) and the tree is an upper bound
# for it in lanes mode, so md and txt are admitted on the tree column in every mode ("Text readers", "Parent column").

# ``.txt`` goes to the same parser as ``.md``, so it takes the md scan and table.
_ALIASES: Final[dict[str, str]] = {Route.TXT: Route.MD}

# The density of the reader's median measured shape, whose row is reserved before the download: the dense end would
# be 31 GB for a 190 MiB csv and serialise every download behind it ("Margin and refusal").
MEDIAN_DENSITY: Final[dict[str, float]] = {Route.CSV: 0.0089, Route.HTML: 0.0108, Route.MD: 0.0037, Route.JSON: 0.0215}

# --- Binary readers ("Binary readers"): first record of a process, file spooled; ``floor`` is the cost of a text-dense
# one-MiB file of the type, which a small file still needs. Reservation = MARGIN x max(floor, base + slope x size). ---
_BINARY_TREE: Final[dict[str, BinaryRow]] = {
    Route.PDF: BinaryRow(1084.9, 736.2, 6.324),
    Route.DOCX: BinaryRow(398.8, 340.0, 4.346),
    Route.PPTX: BinaryRow(372.7, 336.4, 4.403),
    Route.XLSX: BinaryRow(0.0, 123.9, 35.547),
}
_BINARY_PARENT: Final[dict[str, BinaryRow]] = {
    Route.PDF: BinaryRow(170.9, 45.8, 3.052),
    Route.DOCX: BinaryRow(398.7, 340.0, 4.345),
    Route.PPTX: BinaryRow(372.7, 336.2, 4.404),
    Route.XLSX: BinaryRow(0.0, 93.5, 15.050),
}

# The same relation for the same file read into memory instead of spooled ("Binary readers"). Not used to reserve (a record that fell back to memory keeps the old rule); kept so the test that
# a spooled PDF reserves less than the same PDF in memory has one place to read it from.
BYTES_TREE_PDF: Final = BinaryRow(1084.9, 728.8, 8.204)

# --- The refusal line, as a fraction of the memory limit ("Margin and refusal"): csv and json measured to 1.07 times
# under-predicted at worst, so 0.9 / 1.07; md, html and txt have no completing 190 MiB point for their dense shapes. ---
REFUSE_FRACTION: Final[dict[str, float]] = {Route.CSV: 0.84, Route.JSON: 0.84, Route.MD: 0.80, Route.HTML: 0.80}

# A record whose reservation is above this share of the budget is exclusive: nothing else reserves beside a record
# that nearly fills the memory.
EXCLUSIVE_SHARE: Final = 0.5

TEXT_READERS: Final = frozenset(_TREE) | frozenset(_ALIASES)
BINARY_READERS: Final = frozenset(_BINARY_TREE)
# Readers whose cost depends on content, so the file is scanned (the scan counts what ``DENSITY_BYTES`` names).
# json counts colons and `[` weighted by JSON_BRACKET_WEIGHT (docs/parse-memory-estimate.md, "JSON lists": r2 0.960 over
# nine shapes against 0.66 without the brackets). md and csv: see ``shape_scan``.
JSON_BRACKET_WEIGHT: Final = 0.25
DENSITY_BYTES: Final[dict[str, tuple[tuple[bytes, float], ...]]] = {
    Route.CSV: ((b"\n", 1.0),), Route.HTML: ((b"<", 1.0),), Route.JSON: ((b":", 1.0), (b"[", JSON_BRACKET_WEIGHT)), Route.MD: ((b"\n", 1.0),),
}


def table_reader(reader: str | None) -> str | None:
    """The row a reader takes: ``txt`` is ``md``; ``None`` for a reader the table does not cover (unshaped)."""
    if reader is None:
        return None
    key = _ALIASES.get(reader, reader)
    return key if key in _TREE or key in _BINARY_TREE else None


def is_text_reader(reader: str | None) -> bool:
    return table_reader(reader) in _TREE


@dataclass(frozen=True)
class Estimate:
    """What the table says one record needs."""

    reader: str
    basis: str  # a ``Basis`` value, or "binary"
    density: float | None
    reservation_bytes: int  # margined, in the admission column
    tree_bytes: int  # unmargined, whole tree: what the refusal compares
    refuse_fraction: float | None  # None: this estimate is never a ground for refusal

    def refusal(self, size_bytes: int, idle_bytes: int, limit_bytes: int | None) -> "Refusal | None":
        """The refusal this estimate calls for, or ``None``: unmargined estimate plus the idle baseline above
        the reader's fraction of the limit. Only a completed scan is a ground; an unknown limit admits."""
        if self.refuse_fraction is None or not limit_bytes or limit_bytes <= 0:
            return None
        needed = self.tree_bytes + max(0, idle_bytes)
        if needed <= self.refuse_fraction * limit_bytes:
            return None
        return Refusal(self.reader, size_bytes, self.tree_bytes, needed, int(limit_bytes))


@dataclass(frozen=True)
class Refusal:
    reader: str
    size_bytes: int
    estimate_bytes: int
    needed_bytes: int  # estimate plus idle
    limit_bytes: int

    def reason(self) -> str:
        """The user-facing reason kept on the record. Names the size and the limit, not the file."""
        return (
            f"This {_fmt(self.size_bytes)} file needs about {_fmt(self.needed_bytes)} of memory to index, "
            f"more than this installation can give it ({_fmt(self.limit_bytes)} limit). "
            "Split the file, or index it on a machine with more memory."
        )


def _fmt(nbytes: int) -> str:
    gib = nbytes / 2**30
    return f"{gib:.1f} GiB" if gib >= 1 else f"{nbytes / MIB:.0f} MiB"


def slope(row: TextRow, density: float) -> float:
    """MiB of memory per MiB of file at *density*: flat below the first breakpoint, linear between breakpoints,
    and beyond the last the larger of its slope and the fitted line."""
    points = row.breakpoints
    if density <= points[0][0]:
        return points[0][1]
    for (d0, s0), (d1, s1) in zip(points, points[1:], strict=False):
        if density <= d1:
            return s1 if d1 == d0 else s0 + (s1 - s0) * (density - d0) / (d1 - d0)
    return max(points[-1][1], row.line_a + row.line_b * density)


def _text_mib(row: TextRow, size_mib: float, density: float) -> float:
    return row.intercept_mib + slope(row, density) * size_mib


def _binary_mib(row: BinaryRow, size_mib: float) -> float:
    return max(row.floor_mib, row.base_mib + row.slope * size_mib)


def estimate(
    reader: str | None,
    size_bytes: int,
    density: float | None = None,
    *,
    basis: Basis = Basis.SCANNED,
    column: Column = Column.TREE,
) -> Estimate | None:
    """The reservation and the unmargined estimate for one record, or ``None`` for a reader the table does not
    cover (it keeps the flat figure and is shown as ``unshaped``).

    *density* is the whole-file density of a text reader (``SCANNED``); the other bases ignore it:
    ``SIZE_ONLY`` takes the reader's median shape, ``DENSE_END`` the table's last row. Only ``SCANNED`` can be
    refused on. *column* is the admission column; the unmargined estimate is always the tree.
    """
    key = table_reader(reader)
    if key is None or reader is None:
        return None
    size_mib = max(0, size_bytes) / MIB
    if key in _BINARY_TREE:
        tree = _binary_mib(_BINARY_TREE[key], size_mib)
        admitted = tree if column is Column.TREE else _binary_mib(_BINARY_PARENT[key], size_mib)
        return Estimate(reader, "binary", None, _bytes(admitted * MARGIN), _bytes(tree), None)
    if basis is Basis.SCANNED and (density is None or density < 0 or density != density):
        basis = Basis.DENSE_END  # None, negative or NaN is not a measurement
    if basis is Basis.SCANNED:
        at = float(density or 0.0)
    elif basis is Basis.SIZE_ONLY:
        at = MEDIAN_DENSITY[key]
    else:
        at = _TREE[key].breakpoints[-1][0]
    tree_row = _TREE[key]
    tree = _text_mib(tree_row, size_mib, at)
    admitted = _text_mib(_PARENT[key], size_mib, at) if column is Column.PARENT and key in _PARENT else tree
    fraction = REFUSE_FRACTION[key] if basis is Basis.SCANNED else None
    return Estimate(
        reader, basis.value, at if basis is Basis.SCANNED else None,
        _bytes(admitted * MARGIN), _bytes(tree), fraction,
    )


def _bytes(mib: float) -> int:
    return int(mib * MIB)


class RecordNeedsMoreMemory(NonRetryableError):
    """The record's estimate is above what this installation can give any record: it ends with this reason, and a
    retry would meet the same limit. A manual reindex evaluates it again, so a bigger installation may index it."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.reason())
        self.refusal = refusal


@dataclass(frozen=True)
class RecordShape:
    """What the consumer knows of a record's content when it reserves memory.

    ``stage`` is ``"download"`` (before the body: only the size, and the reader the labels select) or ``"parse"``
    (after it: whether the body is a spool file, and the density of it when it was scanned). ``scan_reason`` says
    why a spooled text file has no density; a binary reader has none by design.
    """

    reader: str | None
    stage: str = "download"
    spooled: bool = False
    density: float | None = None
    scan_reason: str | None = None
