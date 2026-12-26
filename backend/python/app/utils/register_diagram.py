"""Deterministic row text for register diagrams that a PDF parser read as a table grid.

A register diagram (a box per field, bit numbers printed above it) comes out of the grid as pairs of
rows: a row of bit labels and, below it, a row of field names in the same columns. Described one row
at a time, the pairing is lost and the answering model guesses which bit a field sits at. This module
finds such pairs and writes the field row's text as ``NAME: bit n; NAME: bits a:b; ...`` from the
printed labels alone, so the text does not depend on a model.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from collections.abc import Sequence

# Bit labels are at most three digits; a merged field name may follow on its own line ("63 62\nSD").
_LABEL_CELL = re.compile(r"\s*(\d{1,3})(?:\s+(\d{1,3}))?(?:\s*\n\s*([^\d\s][^\n]*?))?\s*")
_INTEGER = re.compile(r"\s*\d+\s*")
_MAX_BIT = 127
_MIN_WIDTH = 8


def _label_cell(text: str) -> Optional[tuple[list[int], str]]:
    """The bit numbers printed in a label-row cell and a field name merged after them; None when the cell is not a label."""
    if not text.strip():
        return [], ""
    m = _LABEL_CELL.fullmatch(text)
    if m is None:
        return None
    nums = [int(n) for n in m.group(1, 2) if n is not None]
    return nums, (m.group(3) or "").strip()


def _parse(
    labels: list[tuple[int, int]], fields: list[tuple[str, int]], shared: list[bool]
) -> Optional[list[list[int]]]:
    """Each field's labels (one for a single bit, msb and lsb for a range), or None unless exactly one reading fits.

    Labels mark field edges, so consecutive fields must be contiguous (next msb = previous lsb - 1). The
    grid's columns can put an edge label over the neighbouring field ("11 10" over MDT when 11 closes the
    field before it), so a label that shares its cell with another label (``shared``) may move to an adjacent
    field at a cost; a label alone in its cell stays with its column's field. The cheapest reading wins only
    when it is the only one at that cost.
    """
    starts = [col for _, col in fields]
    ends = [min((s for s in starts if s > start), default=float("inf")) for start in starts]

    def owners(col: int) -> set[int]:
        # A field owns its column and the unnamed columns after it (a wide field's continuation).
        return {k for k in range(len(fields)) if (starts[k] <= col or k == 0) and col < ends[k]}

    label_owners = [owners(col) for _, col in labels]
    # A reading gives a field at most two labels (msb, lsb), so a field owning more would push some onto a neighbour.
    if any(sum(k in o for o in label_owners) > 2 for k in range(len(fields))):
        return None
    memo: dict[tuple[int, int], tuple[float, int, list[list[int]]]] = {}

    def best(k: int, j: int) -> tuple[float, int, list[list[int]]]:
        if k == len(fields) or j == len(labels):
            return (0, 1, []) if k == len(fields) and j == len(labels) else (float("inf"), 0, [])
        if (k, j) in memo:
            return memo[(k, j)]
        result: tuple[float, int, list[list[int]]] = (float("inf"), 0, [])
        if j == 0 or labels[j][0] == labels[j - 1][0] - 1:
            for size in (1, 2):
                taken = range(j, j + size)
                if j + size > len(labels):
                    continue
                cost = 0
                for i in taken:
                    if k in label_owners[i]:
                        continue
                    if not shared[i] or not label_owners[i] & {k - 1, k + 1}:
                        cost = float("inf")
                        break
                    cost += 1
                rest_cost, rest_count, rest = best(k + 1, j + size)
                total = cost + rest_cost
                if total < result[0]:
                    result = (total, rest_count, [[labels[i][0] for i in taken], *rest])
                elif total == result[0] and total != float("inf"):
                    result = (total, result[1] + rest_count, result[2])
        memo[(k, j)] = result
        return result

    cost, count, parsed = best(0, 0)
    return parsed if count == 1 and cost != float("inf") else None


def pair_text(label_row: Sequence[str], name_row: Sequence[str]) -> Optional[str]:
    """``NAME: bit n; NAME: bits a:b`` for a (bit-label row, field-name row) pair, or None when they are not one."""
    width = max(len(label_row), len(name_row))
    columns: list[tuple[str, str]] = []
    for c in range(width):
        cell = (label_row[c] if c < len(label_row) else "", name_row[c] if c < len(name_row) else "")
        # Docling repeats a spanning cell in every column it covers.
        if cell != ("", "") and columns and columns[-1] == cell:
            continue
        columns.append(cell)

    labels: list[tuple[int, int]] = []
    shared: list[bool] = []
    fields: list[tuple[str, int]] = []
    label_cells = 0
    for c, (label, name) in enumerate(columns):
        parsed = _label_cell(label)
        if parsed is None:
            return None
        nums, merged_name = parsed
        if nums:
            label_cells += 1
            if len(nums) == 2 and nums[0] <= nums[1]:
                return None
            labels.extend((n, c) for n in nums)
            shared.extend([len(nums) > 1] * len(nums))
        # Two names in one cell ("VTVM WPRI") means the grid merged boxes, so the bits can't be split between them.
        if len(merged_name.split()) > 1 or len(name.split()) > 1:
            return None
        if merged_name:
            fields.append((merged_name, c))
        if name.strip():
            fields.append((name.strip(), c))

    values = [n for n, _ in labels]
    named = [name for name, _ in fields if not _INTEGER.fullmatch(name)]
    if (
        label_cells < 2
        or len(named) < 2
        or 2 * len(named) < len(fields)
        or any(a <= b for a, b in zip(values, values[1:]))
        or values[0] > _MAX_BIT
        or values[-1] % 8
        or values[0] - values[-1] + 1 < _MIN_WIDTH
    ):
        return None

    spans = _parse(labels, fields, shared)
    if spans is None:
        return None
    return "; ".join(
        f"{name}: bit {s[0]}" if len(s) == 1 else f"{name}: bits {s[0]}:{s[1]}"
        for (name, _), s in zip(fields, spans)
    )


def register_pairs(rows: Sequence[Sequence[str]]) -> dict[int, tuple[int, str]]:
    """Field-name row index -> (its bit-label row index, its pairing text), for every pair found in the grid."""
    pairs: dict[int, tuple[int, str]] = {}
    for g in range(len(rows) - 1):
        if g in pairs:
            continue
        text = pair_text(rows[g], rows[g + 1])
        if text:
            pairs[g + 1] = (g, text)
    return pairs


def apply_register_pairs(
    row_texts: Sequence[str], header_rows: int, pairs: dict[int, tuple[int, str]]
) -> list[str]:
    """``row_texts`` (one per grid row from ``header_rows``) with each field row replaced by its pairing and each label row emptied.

    An emptied row builds no block, so a pair yields one row. The row's earlier text is dropped: it was built per row
    (a description, or a column map keyed by the first label row) and can state bit positions that contradict the pairing.
    """
    if not pairs:
        return list(row_texts)
    label_rows = {label for label, _ in pairs.values()}
    out: list[str] = []
    for i, text in enumerate(row_texts):
        g = header_rows + i
        if g in label_rows:
            out.append("")
        elif g in pairs:
            out.append(pairs[g][1])
        else:
            out.append(text)
    return out
