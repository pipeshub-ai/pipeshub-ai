"""A chart's table of values as text blocks that each read alone.

Shared by the PowerPoint reader (``pptx/chart_smartart.py``) and the Docling blocks converter (a Word file's native
charts). Loads neither Docling nor python-pptx: the converter runs on the event loop of services that hold neither.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

MAX_CHART_ROWS = 2_000
# Rows past MAX_CHART_CELLS // columns are not built; series are never dropped.
MAX_CHART_CELLS = 200_000
# shortcut: a character budget, not tokens. Number-heavy table text runs about 1.5 characters per cl100k token, so a
# block stays near 400 tokens: inside a 512-token embedding window with room for a context line. A deployment with a
# smaller window cuts a block into windows again; count tokens here if one ever does.
CHART_BLOCK_CHARS = 600
# A title, axis title or series name past this is cut, so the header every block repeats stays well inside a block.
MAX_CHART_LABEL_CHARS = 80
# A wide chart's series are split into column groups, each in its own blocks with the category column, so a header
# cell keeps at least this much of its series name and every block fits.
MIN_HEADER_CELL_CHARS = 24


def docling_chart_text(picture: dict[str, Any]) -> list[str]:
    """The text blocks of a chart Docling kept as a picture with its values (``meta.tabular_chart`` of the exported
    item: the first row names the series, the first column the categories). Empty when it holds no value."""
    meta = picture.get("meta") or {}
    chart = meta.get("tabular_chart") or {}
    grid = (chart.get("chart_data") or {}).get("grid") or []
    table = [[str(cell.get("text") or "").strip() for cell in row] for row in grid]
    if not any(any(row[1:]) for row in table[1:]):
        return []
    names, rows = table[0], table[1:]
    header = [names[0] or "Category", *(cut(name, MAX_CHART_LABEL_CHARS) or f"Series {i}" for i, name in enumerate(names[1:], 1))]
    predictions = (meta.get("classification") or {}).get("predictions") or [{}]
    kind = str(predictions[0].get("class_name") or "").replace("_", " ")
    title = cut(" ".join(str(chart.get("title") or "").split()), MAX_CHART_LABEL_CHARS)
    lead = "Chart" + (f": {title}" if title else "") + (f" ({kind})" if kind else "")
    kept = rows[:min(MAX_CHART_ROWS, max(MAX_CHART_CELLS // len(header), 1))]
    blocks = chart_table_blocks([lead], header, kept, grouped=True)
    if len(kept) < len(rows):
        blocks.append(f"{lead}\nOnly the first {len(kept)} of this chart's {len(rows)} rows are indexed.")
    return blocks


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def _markdown_line(cells: list[str]) -> str:
    return "| " + " | ".join(map(_escaped, cells)) + " |"


def _escaped(cell: object) -> str:
    return str(cell).replace("|", "\\|").replace("\n", " ")


def _header_names(header: list[str], groups: list[list[int]], limits: list[int]) -> list[list[str]]:
    """Each group's header cells (escaped), cut to that group's limit from the middle, so names that share a start keep
    the tail that tells them apart ("Net revenue Nort…ment 2017"). Cut names that match another column's anywhere in
    the chart get their column number ("…#3") instead, never one another column already shows."""
    shown = [[_middle_fit(header[c], limit) for c in [0, *group]] for group, limit in zip(groups, limits, strict=True)]
    columns_by_name: dict[str, set[int]] = defaultdict(set)
    for group, names in zip(groups, shown, strict=True):
        for c, name in zip([0, *group], names, strict=True):
            columns_by_name[name].add(c)

    def clashes(c: int, name: str) -> bool:
        return len(columns_by_name[name]) > 1 and name != _escaped(header[c])

    taken = {name for group, names in zip(groups, shown, strict=True)
             for c, name in zip([0, *group], names, strict=True) if not clashes(c, name)}
    numbered: dict[tuple[int, int], str] = {}
    out = []
    for group, names, limit in zip(groups, shown, limits, strict=True):
        cells = []
        for c, name in zip([0, *group], names, strict=True):
            if not clashes(c, name) or limit <= len(f"#{c + 1}") + 1:
                cells.append(name)
                continue
            if (c, limit) not in numbered:
                tag, k = f"#{c + 1}", 0
                while (candidate := _fit(header[c], limit - len(tag)) + tag) in taken:
                    k += 1
                    tag = f"#{c + 1}.{k}"
                taken.add(candidate)
                numbered[(c, limit)] = candidate
            cells.append(numbered[(c, limit)])
        out.append(cells)
    return out


def _escaped_len(text: str) -> int:
    return len(text) + text.count("|")


def _head(text: str, room: int) -> str:
    """The longest start of *text* whose escaped form fits *room*: an escape pair is never split."""
    used = 0
    for end, char in enumerate(text):
        used += 2 if char == "|" else 1
        if used > room:
            return text[:end]
    return text


def _fit(text: str, limit: int) -> str:
    """*text* escaped, cut at the end to *limit* characters."""
    if _escaped_len(text) <= limit:
        return _escaped(text)
    return _escaped(_head(text, limit - 1)) + "\u2026"


def _middle_fit(text: str, limit: int) -> str:
    """*text* escaped, cut from the middle to *limit* characters."""
    if _escaped_len(text) <= limit or limit < 8:
        return _fit(text, limit)
    tail = _head(text[::-1], (limit - 1) // 3)[::-1]
    return _escaped(_head(text, limit - 1 - _escaped_len(tail))) + "\u2026" + _escaped(tail)


def _fitted_line(row: list[str], room: int) -> str:
    """A table row in at most *room* characters where it can: the longest cells are cut first, short ones stay."""
    line = _markdown_line(row)
    if len(line) <= room:
        return line
    budget = room - 4 - 3 * (len(row) - 1)
    lengths = sorted(_escaped_len(str(cell)) for cell in row)
    cap = max(budget, 1)
    for i, length in enumerate(lengths):
        share = budget // (len(lengths) - i)
        if length > share:
            cap = max(share, 1)
            break
        budget -= length
    return "| " + " | ".join(_fit(str(cell), cap) for cell in row) + " |"


def chart_table_blocks(lead: list[str], header: list[str], rows: list[list[str]], *, grouped: bool) -> list[str]:
    """The table cut into blocks of at most ``CHART_BLOCK_CHARS``, each led by the chart's lines and a header row.
    The header takes at most half of what the chart's lines leave, so rows fit beside it. With *grouped*, the columns
    after the first are split, in order, into groups that fit; a group's blocks hold the first column and its own."""
    lead_text = "\n".join(line for line in lead if line)
    share = (CHART_BLOCK_CHARS - len(lead_text)) // 2
    groups: list[list[int]] = [[]]
    width = 4 + _header_width(header[0])
    for column in range(1, len(header)):
        if grouped and groups[-1] and width + _header_width(header[column]) > share:
            groups.append([])
            width = 4 + _header_width(header[0])
        groups[-1].append(column)
        width += _header_width(header[column])
    limits = [max((share - 9 * (len(group) + 1) - 4) // (len(group) + 1), 1) for group in groups]
    names = _header_names(header, groups, limits)
    blocks: list[str] = []
    for group, cells in zip(groups, names, strict=True):
        columns = [0, *group]
        blocks.extend(_packed(lead_text, cells, [[row[c] for c in columns] for row in rows]))
    return blocks


def _header_width(cell: str) -> int:
    # A header cell and its separator take 9 characters besides the name; a long name is cut, keeping at least this.
    return min(len(cell), MIN_HEADER_CELL_CHARS) + 9


def _packed(lead_text: str, cells: list[str], rows: list[list[str]]) -> list[str]:
    """*rows* packed into blocks under the chart's lines and the header *cells* (already escaped and cut). A row too
    long for a block on its own has its longest cells cut, so no block passes ``CHART_BLOCK_CHARS`` and gets split
    into windows that lose the header."""
    head = "\n".join([lead_text, "| " + " | ".join(cells) + " |", _markdown_line(["---"] * len(cells))])
    room = CHART_BLOCK_CHARS - len(head) - 1
    blocks, current, size = [], [], len(head)
    for row in rows:
        line = _fitted_line(row, room)
        if current and size + 1 + len(line) > CHART_BLOCK_CHARS:
            blocks.append("\n".join([head, *current]))
            current, size = [], len(head)
        current.append(line)
        size += 1 + len(line)
    blocks.append("\n".join([head, *current]))
    return blocks
