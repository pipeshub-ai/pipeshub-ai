"""Docling's PowerPoint backend, plus the text of charts and SmartArt diagrams, so both are indexed and citable.

Docling keeps a chart as a picture with no image (which indexing skips) and drops SmartArt text entirely. This backend
adds, at the slide and frame of each:

- a chart: text items with its type, title, axis titles and a table of its cached values as the slide shows them
  (the chart's number format applied, every level of multi-level categories, the X values of XY charts), cut into
  blocks that each repeat the header. The picture stays, for previews. It is text, not a table, so table enrichment
  never sends the values to a model to rewrite.
- a SmartArt diagram: one text item listing its nodes in tree order, read from the diagram's data part.

A chart or diagram that cannot be read is skipped with a warning (slide number and error type only) and never fails
the deck. Imported only where a converter is built: the module loads Docling.
"""
from __future__ import annotations

import logging
from bisect import bisect_right
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from docling.backend.mspowerpoint_backend import (
    MsPowerpointDocumentBackend,
    _is_date_format,
    _serial_to_iso,
)
from docling.document_converter import PowerpointFormatOption
from docling_core.types.doc import ContentLayer, DocItemLabel, Size
from lxml import etree
from pptx.chart.plot import PlotTypeInspector
from pptx.oxml.ns import qn
from pptx.shapes.group import GroupShape

from app.modules.parsers.pptx.number_format import format_number

if TYPE_CHECKING:
    from docling_core.types.doc.document import DoclingDocument

logger = logging.getLogger(__name__)

MAX_CHART_ROWS = 2_000
# Rows past MAX_CHART_CELLS // columns are not built (one counts-only line says so); series are never dropped.
MAX_CHART_CELLS = 200_000
# Plots and axes of one chart that are looked at. Office draws at most two groups of axes with a few kinds of plot on each.
MAX_CHART_PLOTS = 32
MAX_CHART_AXES = 32
# Levels of a chart's categories that are read, from the labels beside the values outwards.
MAX_CATEGORY_LEVELS = 16
# shortcut: a character budget, not tokens. Number-heavy table text runs about 1.5 characters per cl100k token, so a
# block stays near 400 tokens: inside a 512-token embedding window with room for a context line. A deployment with a
# smaller window cuts a block into windows again; count tokens here if one ever does.
CHART_BLOCK_CHARS = 600
# A title, axis title or series name past this is cut, so the header every block repeats stays well inside a block.
MAX_CHART_LABEL_CHARS = 80
# A wide chart's series are split into column groups, each in its own blocks with the category column, so a header
# cell keeps at least this much of its series name and every block fits.
MIN_HEADER_CELL_CHARS = 24
MAX_DIAGRAM_NODES = 2_000
MAX_DIAGRAM_CHARS = 20_000
MAX_DIAGRAM_NODE_CHARS = 1_000
# One file's charts together (and, counted apart, its diagrams). Any number of frames may name one part, and each is read
# and adds its text again, so the caps above do not bound a file. Checked before a part is read: the one that passes a
# limit is kept whole.
MAX_DOCUMENT_DRAWINGS = 2_000
MAX_DOCUMENT_DRAWING_ELEMENTS = 2_000_000
MAX_DOCUMENT_DRAWING_CHARS = 10_000_000
# What a part that could not be read counts for, as its size is not known.
UNREADABLE_DRAWING_ELEMENTS = 20_000

_DGM = "{http://schemas.openxmlformats.org/drawingml/2006/diagram}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_DIAGRAM_URI = _DGM[1:-1]
_NS = {"c": "http://schemas.openxmlformats.org/drawingml/2006/chart", "a": _A[1:-1]}
_VALUE_PATH = f"./{{{_NS['c']}}}val//{{{_NS['c']}}}pt/{{{_NS['c']}}}v"
_XY_PLOTS = frozenset({"scatterChart", "bubbleChart"})
_LABELLED_VALUES = frozenset({"c:val", "c:yVal"})
# Points a diagram's author types into; the others (doc, pres, parTrans, sibTrans) hold layout, not content.
_TEXT_POINTS = frozenset({"node", "asst"})
_XML_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)


def pptx_format_option() -> PowerpointFormatOption:
    return PowerpointFormatOption(backend=ChartAndDiagramTextBackend)


class DrawingBudget:
    """What one document's charts, or its diagrams, may still cost. A backend, made for one document, holds its own. A
    chart past it stays as a picture without text or image, and so does the first diagram past it, which stands for
    all that are left out. One warning says so for each."""

    def __init__(self) -> None:
        self._drawings = self._elements = self._chars = 0
        self._logged = False

    def take(self) -> bool:
        """Count one more drawing, or answer False when the document's budget is spent and it is not to be read."""
        if (
            self._drawings < MAX_DOCUMENT_DRAWINGS
            and self._elements < MAX_DOCUMENT_DRAWING_ELEMENTS
            and self._chars < MAX_DOCUMENT_DRAWING_CHARS
        ):
            self._drawings += 1
            return True
        if not self._logged:
            self._logged = True
            logger.warning(
                "drawing_text.budget_spent",
                extra={"drawing_count": self._drawings, "element_count": self._elements, "char_count": self._chars},
            )
        return False

    def add_part(self, root: Any) -> None:  # noqa: ANN401 - an lxml element
        self._elements += int(etree._Element.xpath(root, "count(.//*)"))

    def add_unreadable_part(self) -> None:
        self._elements += UNREADABLE_DRAWING_ELEMENTS

    def add_text(self, texts: list[str]) -> None:
        self._chars += sum(map(len, texts))


class ChartAndDiagramTextBackend(MsPowerpointDocumentBackend):
    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401 - Docling's
        self._chart_budget = DrawingBudget()
        self._diagram_budget = DrawingBudget()
        super().__init__(*args, **kwargs)

    def _chart_to_table_data(self, chart: Any, plots: Any) -> None:  # noqa: ANN401 - Docling's
        """No table of a chart's values beside its picture: ``chart_text`` makes the text, and nothing reads the table."""

    def _add_picture_without_image(self, shape, parent_slide, slide_ind, doc, slide_size) -> None:  # noqa: ANN001
        try:
            prov = self._generate_prov(shape, slide_ind, "", slide_size)
        except MemoryError:
            raise
        except Exception:  # a malformed frame: kept without its position, and never fails the deck
            prov = None
        doc.add_picture(parent=parent_slide, prov=prov)

    def _handle_chart(self, shape, parent_slide, slide_ind, doc, slide_size):  # noqa: ANN001, ANN202 - Docling's
        if not self._chart_budget.take():
            self._add_picture_without_image(shape, parent_slide, slide_ind, doc, slide_size)
            return
        texts_before, pictures_before = len(doc.texts), len(doc.pictures)
        try:
            super()._handle_chart(shape, parent_slide, slide_ind, doc, slide_size)
        except MemoryError:
            raise
        except Exception as exc:  # Docling cannot classify or tabulate every chart; that never fails the deck
            logger.warning("pptx.chart_picture_skipped", extra={"slide_number": slide_ind + 1, "error_type": type(exc).__name__})
        # Docling adds the chart's whole title as the picture's caption, which ``chart_text`` cuts short.
        self._chart_budget.add_text([item.text for item in doc.texts[texts_before:]])
        try:
            chart = shape.chart
            self._chart_budget.add_part(chart.element)
            texts = chart_text(chart, slide_ind + 1)
            self._chart_budget.add_text(texts)
        except MemoryError:
            raise
        except Exception as exc:  # one unreadable chart never fails the deck
            logger.warning("pptx.chart_text_skipped", extra={"slide_number": slide_ind + 1, "error_type": type(exc).__name__})
            return
        try:
            # Every position is read before any item is added, so a malformed frame adds none of the chart's text.
            provs = [self._generate_prov(shape, slide_ind, text, slide_size) for text in texts]
            for text, prov in zip(texts, provs):
                # Added inside the walk, so a hidden chart's text is moved to the invisible layer with its picture.
                item = doc.add_text(label=DocItemLabel.TEXT, text=text, parent=parent_slide, prov=prov)
                if len(doc.pictures) > pictures_before and not doc.pictures[pictures_before].references:
                    doc.pictures[pictures_before].references.append(item.get_ref())  # this picture's values are indexed
        except MemoryError:
            raise
        except Exception as exc:  # a malformed frame (position, or an item Docling refuses) skips this chart only
            logger.warning("pptx.chart_text_skipped", extra={"slide_number": slide_ind + 1, "error_type": type(exc).__name__})

    def convert(self) -> DoclingDocument:
        doc = super().convert()
        if self.pptx_obj is None:
            return doc
        # Docling's slide walk is a closure that skips graphic frames it does not know, so diagrams are added after
        # it, at the end of their slide. shortcut: not placed among the slide's shapes; fine for retrieval and
        # citations (same slide and frame), revisit if reading order inside a slide ever matters.
        slide_groups = {group.name: group for group in doc.groups if group.name.startswith("slide-")}
        size = Size(width=self.pptx_obj.slide_width, height=self.pptx_obj.slide_height)
        start, end = self.page_range
        left_out = False
        for slide_ind, slide in list(enumerate(self.pptx_obj.slides))[start - 1:end]:
            group = slide_groups.get(f"slide-{slide_ind}")
            if group is None:
                continue
            hidden_slide = slide._element.get("show") in ("0", "false")
            for frame, hidden in self._diagram_frames(slide.shapes, hidden=False):
                if not self._diagram_budget.take():
                    if not left_out and not hidden and not hidden_slide:
                        left_out = True
                        self._add_picture_without_image(frame, group, slide_ind, doc, size)
                    continue
                text = self._diagram_text(slide, frame, slide_ind + 1)
                if not text:
                    continue
                try:
                    prov = self._generate_prov(frame, slide_ind, text, size)
                    item = doc.add_text(label=DocItemLabel.TEXT, text=text, parent=group, prov=prov)
                    if hidden or hidden_slide:
                        item.content_layer = ContentLayer.INVISIBLE  # as Docling keeps hidden shapes and slides
                except MemoryError:
                    raise
                except Exception as exc:  # a malformed frame (position, or an item Docling refuses) skips this diagram only
                    logger.warning(
                        "pptx.diagram_text_skipped", extra={"slide_number": slide_ind + 1, "error_type": type(exc).__name__},
                    )
        return doc

    def _diagram_frames(self, shapes: Any, *, hidden: bool) -> Any:  # noqa: ANN401 - python-pptx shapes
        for shape in self._iter_shapes_by_position(shapes):
            shape_hidden = hidden or self._is_hidden_shape(shape)
            if isinstance(shape, GroupShape):
                yield from self._diagram_frames(shape.shapes, hidden=shape_hidden)
            elif shape._element.xpath("./a:graphic/a:graphicData/@uri") == [_DIAGRAM_URI]:
                yield shape, shape_hidden

    def _diagram_text(self, slide: Any, frame: Any, slide_number: int) -> str | None:  # noqa: ANN401
        try:
            rel_id = frame._element.xpath("./a:graphic/a:graphicData/*")[0].get(f"{_R}dm")
            root = etree.fromstring(slide.part.related_part(rel_id).blob, _XML_PARSER)
            self._diagram_budget.add_part(root)
            lines, total, cut = diagram_lines(root)
            text = "\n".join(lines)
            self._diagram_budget.add_text([text])
        except MemoryError:
            raise
        except Exception as exc:  # a missing or malformed data part skips this diagram only
            self._diagram_budget.add_unreadable_part()
            logger.warning("pptx.diagram_text_skipped", extra={"slide_number": slide_number, "error_type": type(exc).__name__})
            return None
        if len(lines) < total or cut:
            logger.warning(
                "pptx.diagram_text_capped",
                extra={"slide_number": slide_number, "node_count": total, "kept_count": len(lines), "cut_count": cut},
            )
        return text or None


# -- charts ------------------------------------------------------------------------------------------------------------

def chart_text(chart: Any, slide_number: int) -> list[str]:  # noqa: ANN401 - a python-pptx chart
    """The chart as text blocks. Each starts with the chart's title and type, its axis titles and the table's header
    row, then holds as many rows as fit ``CHART_BLOCK_CHARS``, so every block reads alone (as a table row carries its
    column names) and none is cut into embedding windows that lose the header. A chart with more series than one
    block's header holds is split into column groups: each group's blocks carry the category column and its series.

    Read from the chart XML, not python-pptx's plot classes: python-pptx has no class for 3-D, bar-of-pie, stock or
    surface plots, and its readers walk every declared point. At most ``MAX_CHART_ROWS`` rows are built."""
    plots = MsPowerpointDocumentBackend._chart_plots(chart)[:MAX_CHART_PLOTS]
    if not plots:
        return []
    date1904 = bool(chart.element.date_1904)
    kinds = " + ".join(dict.fromkeys(_kind(x_chart, plot) for x_chart, plot in plots))
    title = _cut(MsPowerpointDocumentBackend._chart_title_text(chart) or "", MAX_CHART_LABEL_CHARS)
    first = _cut(f"Chart: {title} ({kinds})" if title else f"Chart ({kinds})", 2 * MAX_CHART_LABEL_CHARS)
    category_plots = [x for x, _ in plots if etree.QName(x).localname not in _XY_PLOTS]
    xy_plots = [x for x, _ in plots if etree.QName(x).localname in _XY_PLOTS]
    blocks: list[str] = []
    remaining, declared = MAX_CHART_ROWS, 0
    for kind_plots, table in ((category_plots, _category_table), (xy_plots, _xy_table)):
        if not kind_plots:
            continue
        axis_line, header, rows, total = table(chart, kind_plots, date1904=date1904, limit=remaining)
        if len(rows) < min(total, remaining):
            logger.info(
                "pptx.chart_cells_capped",
                extra={"slide_number": slide_number, "column_count": len(header), "row_count": total,
                       "kept_count": len(rows)},
            )
        declared += total
        remaining -= len(rows)
        blocks.extend(_blocks([first, axis_line], header, rows, grouped=table is _category_table))
    if declared > MAX_CHART_ROWS:
        logger.warning(
            "pptx.chart_text_capped",
            extra={"slide_number": slide_number, "row_count": declared, "kept_count": MAX_CHART_ROWS - remaining},
        )
    return blocks


def _xp(element: Any, expression: str) -> list[Any]:  # noqa: ANN401
    # lxml's own xpath with the namespaces given: python-pptx registers no class for some plot elements (3-D, stock,
    # surface, bar-of-pie), and its own ``xpath`` exists only on the elements it does.
    return etree._Element.xpath(element, expression, namespaces=_NS)


def _kind(x_chart: Any, plot: Any) -> str:  # noqa: ANN401
    try:
        return PlotTypeInspector.chart_type(plot).name.lower().replace("_", " ")
    except MemoryError:
        raise
    except Exception:  # a plot python-pptx cannot classify (3-D, stock, surface): named by its element
        return etree.QName(x_chart).localname.removesuffix("Chart")


def _axes(chart: Any, x_chart: Any, tags: str) -> list[Any]:  # noqa: ANN401
    ids = set(_xp(x_chart, "./c:axId/@val"))
    found = _xp(chart.element.chart.plotArea, " | ".join(f"./{tag}" for tag in tags.split()))[:MAX_CHART_AXES]
    return [axis for axis in found if ids & set(_xp(axis, "./c:axId/@val"))]


def _axis_title(axis: Any) -> str:  # noqa: ANN401
    if axis is None:
        return ""
    paragraphs = ("".join(_xp(p, ".//a:t/text()")).strip() for p in _xp(axis, "./c:title/c:tx/c:rich/a:p"))
    text = " ".join(p for p in paragraphs if p) or "".join(_xp(axis, "./c:title/c:tx/c:strRef//c:v/text()"))
    return _cut(text.strip(), MAX_CHART_LABEL_CHARS)


def _axis_format(axis: Any) -> str | None:  # noqa: ANN401
    return _unlinked_format(_xp(axis, "./c:numFmt")) if axis is not None else None


def _unlinked_format(num_fmts: list[Any]) -> str | None:
    """A format the author set (not linked to the source data), which is what the slide shows."""
    for num_fmt in num_fmts:
        if num_fmt.get("sourceLinked") in ("0", "false") and num_fmt.get("formatCode"):
            return num_fmt.get("formatCode")
    return None


def _axis_line(names: tuple[str, str], titles: tuple[str, str]) -> str:
    return " ".join(f"{name} axis: {title}." for name, title in zip(names, titles, strict=True) if title)


def _category_table(
    chart: Any, plots: list[Any], *, date1904: bool, limit: int,  # noqa: ANN401
) -> tuple[str, list[str], list[list[str]], int]:
    """(axis line, header, at most *limit* rows, rows the chart declares)."""
    axes = _axes(chart, plots[0], "c:catAx c:dateAx")
    axis = axes[0] if axes else None
    value_axes = _axes(chart, plots[0], "c:valAx")
    # A series with no cached value carries no data: skipped, so empty series cost neither columns nor rows.
    series = [(x, ser, i) for i, (x, ser) in enumerate((x, ser) for x in plots for ser in _xp(x, "./c:ser"))
              if ser.find(_VALUE_PATH) is not None]
    limit = min(limit, max(MAX_CHART_CELLS // (len(series) + 1), 1))
    labels, total = _categories(axis, plots[0], date1904=date1904, limit=limit)
    names, columns, formats = [], [], {}
    for x, ser, index in series:
        if x not in formats:
            formats[x] = (next((f for f in map(_axis_format, _axes(chart, x, "c:valAx")) if f), None), _label_format(x))
        names.append(_series_name(ser, index))
        values, declared = _values(ser, "c:val", *formats[x], date1904=date1904, limit=limit)
        columns.append(values)
        total = max(total, declared)
    header = [_axis_title(axis) or ("Category" if labels else "Point"), *names]
    rows = [
        [labels[i] if i < len(labels) else ("" if labels else str(i + 1)), *(column.get(i, "") for column in columns)]
        for i in range(min(total, limit))
    ]
    titles = (_axis_title(axis), _axis_title(value_axes[0]) if value_axes else "")
    return _axis_line(("Category", "Value"), titles), header, rows, total


def _categories(axis: Any, x_chart: Any, *, date1904: bool, limit: int) -> tuple[list[str], int]:  # noqa: ANN401
    """The first series' cached category labels (at most *limit*) and how many it declares. Multi-level categories
    read every level, the parent first, so a leaf keeps the group it belongs to."""
    found = _xp(x_chart, "./c:ser[1]/c:cat")
    if not found:
        return [], 0
    cat = found[0]
    declared = _count(cat)
    levels = _xp(cat, ".//c:multiLvlStrCache/c:lvl")[:MAX_CATEGORY_LEVELS]
    if levels:
        # A level's point idx is the first leaf it spans; the first level is the leaves'. One label per idx, so
        # duplicate indexes in a crafted part cost nothing per leaf.
        # A parent label repeats on every leaf it spans, so it is cut like a series name: a long one costs no more
        # than that per row. A leaf label is kept whole (its tail may be what tells two rows apart); a row too long
        # for a block is cut when the block is built.
        leaf_level = levels[0]
        by_idx = [dict(sorted((int(pt.get("idx")), _parent_or_leaf(pt, lvl is leaf_level)) for pt in _xp(lvl, "./c:pt")))
                  for lvl in reversed(levels)]
        whole = max(declared, max((max(level) + 1 for level in by_idx if level), default=0))
        parents, leaves, labels = [(list(level), level) for level in by_idx[:-1]], by_idx[-1], []
        for i in range(min(whole, limit)):
            parts = [_spanning(starts, level, i) for starts, level in parents] + [leaves.get(i, "")]
            labels.append(" / ".join(p for p in parts if p))
        return labels, whole
    points = {}
    for pt in _xp(cat, ".//c:pt"):
        idx = int(pt.get("idx"))
        declared = max(declared, idx + 1)
        if idx < limit:
            points[idx] = pt.findtext(qn("c:v")) or ""
    labels = [points.get(i, "") for i in range(min(declared, limit))]
    if axis is not None and _dates(axis, cat):
        labels = [_serial_to_iso(label, date1904) if label else label for label in labels]
    return labels, declared


def _parent_or_leaf(pt: Any, leaf: bool) -> str:  # noqa: ANN401
    text = pt.findtext(qn("c:v")) or ""
    return text if leaf else _cut(text, MAX_CHART_LABEL_CHARS)


def _spanning(starts: list[int], labels: dict[int, str], leaf: int) -> str:
    """The label of the last parent point starting at or before *leaf* (*starts* sorted)."""
    at = bisect_right(starts, leaf)
    return labels[starts[at - 1]] if at else ""


def _dates(axis: Any, cat: Any) -> bool:  # noqa: ANN401
    """The categories show as dates: a date axis, or a text axis whose format (its own, or the data's) is a date."""
    if axis.tag == qn("c:dateAx"):
        return True
    num_fmt = _xp(axis, "./c:numFmt")
    if num_fmt and num_fmt[0].get("sourceLinked") not in ("1", "true"):
        return _is_date_format(num_fmt[0].get("formatCode", ""))
    return _is_date_format("".join(_xp(cat, ".//c:numCache/c:formatCode/text()")))


def _count(source: Any) -> int:  # noqa: ANN401
    declared = _xp(source, ".//c:ptCount/@val")
    return int(declared[0]) if declared else 0


def _series_name(ser: Any, index: int) -> str:  # noqa: ANN401
    name = "".join(_xp(ser, "./c:tx//c:v/text()")) or "".join(_xp(ser, "./c:tx//a:t/text()"))
    return _cut(name, MAX_CHART_LABEL_CHARS) or f"Series {index + 1}"


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def _label_format(element: Any) -> str | None:  # noqa: ANN401
    """The format an author set for the data labels of a series or a plot."""
    return _unlinked_format(_xp(element, "./c:dLbls/c:numFmt"))


def _values(
    ser: Any, tag: str, axis_format: str | None, plot_label_format: str | None, *, date1904: bool, limit: int,  # noqa: ANN401
) -> tuple[dict[int, str], int]:
    """A series' cached points under *tag* below *limit*, by index, as the slide shows them, and how many it declares.
    *plot_label_format*: read once for a plot, not for each of its series."""
    found = _xp(ser, f"./{tag}")
    if not found:
        return {}, 0
    source = found[0]
    # A data label's format is the plotted value's: X values and bubble sizes keep their axis or cache format.
    label_format = (_label_format(ser) or plot_label_format) if tag in _LABELLED_VALUES else None
    cache_format = "".join(_xp(source, ".//c:formatCode/text()")) or None
    declared = _count(source)
    points: dict[int, str] = {}
    for point in _xp(source, ".//c:pt"):
        idx = int(point.get("idx"))
        declared = max(declared, idx + 1)
        raw = point.findtext(qn("c:v"))
        if raw is None or idx >= limit:
            continue
        code = label_format or point.get("formatCode") or cache_format
        if (not code or code.lower() == "general") and axis_format:
            code = axis_format
        points[idx] = format_number(raw, code, date1904=date1904)
    return points, declared


def _xy_table(
    chart: Any, plots: list[Any], *, date1904: bool, limit: int,  # noqa: ANN401
) -> tuple[str, list[str], list[list[str]], int]:
    axes = _axes(chart, plots[0], "c:valAx")
    horizontal = [a for a in axes if _xp(a, "./c:axPos/@val") in (["b"], ["t"])]
    vertical = [a for a in axes if a not in horizontal]
    x_axis, y_axis = (horizontal or [None])[0], (vertical or [None])[0]
    x_format, y_format = _axis_format(x_axis), _axis_format(y_axis)
    sized = any(etree.QName(x).localname == "bubbleChart" for x in plots)
    rows: list[list[str]] = []
    total = index = 0
    for x in plots:
        labels = _label_format(x)
        for ser in _xp(x, "./c:ser"):
            name = _series_name(ser, index)
            index += 1
            room = max(limit - len(rows), 0)
            xs, _ = _values(ser, "c:xVal", x_format, None, date1904=date1904, limit=room)
            ys, count = _values(ser, "c:yVal", y_format, labels, date1904=date1904, limit=room)
            sizes, _ = _values(ser, "c:bubbleSize", None, None, date1904=date1904, limit=room) if sized else ({}, 0)
            total += count
            rows.extend(
                [name, xs.get(i, ""), ys.get(i, ""), *([sizes.get(i, "")] if sized else [])] for i in range(min(count, room))
            )
    titles = (_axis_title(x_axis), _axis_title(y_axis))
    header = ["Series", titles[0] or "X", titles[1] or "Y", *(["Size"] if sized else [])]
    return _axis_line(("X", "Y"), titles), header, rows, total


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


def _blocks(lead: list[str], header: list[str], rows: list[list[str]], *, grouped: bool) -> list[str]:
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


# -- SmartArt ----------------------------------------------------------------------------------------------------------

def diagram_lines(root: Any) -> tuple[list[str], int, int]:  # noqa: ANN401 - the data part's root element
    """The diagram's node texts as an indented list in tree order, within the caps; how many nodes it has; how many
    were cut to ``MAX_DIAGRAM_NODE_CHARS`` (ending in an ellipsis), so one huge node never crowds out the rest.

    Tree order follows the ``parOf`` connections (the default type) from the document point, siblings by ``srcOrd``.
    A node no connection reaches follows, in the order the part lists it."""
    texts: dict[str | None, str] = {}
    kinds: dict[str | None, str] = {}
    for point in root.iterfind(f"{_DGM}ptLst/{_DGM}pt"):
        model_id, kind = point.get("modelId"), point.get("type", "node")
        kinds[model_id] = kind
        if kind in _TEXT_POINTS and (text := _point_text(point)):
            texts[model_id] = text
    children: dict[str | None, list[tuple[int, str | None]]] = defaultdict(list)
    for connection in root.iterfind(f"{_DGM}cxnLst/{_DGM}cxn"):
        if connection.get("type", "parOf") == "parOf":
            children[connection.get("srcId")].append((_order(connection.get("srcOrd")), connection.get("destId")))

    ordered: list[tuple[int, str]] = []
    seen: set[str | None] = set()
    stack = [(model_id, -1) for model_id, kind in reversed(kinds.items()) if kind == "doc"]
    while stack:  # depth first without recursion: a chain of thousands of nodes is still a valid part
        model_id, level = stack.pop()
        if model_id in seen:
            continue
        seen.add(model_id)
        if model_id in texts:
            ordered.append((max(level, 0), texts[model_id]))
        stack.extend((child, level + 1) for _, child in sorted(children.get(model_id, ()), key=lambda c: (c[0], c[1] or ""), reverse=True))
    ordered.extend((0, text) for model_id, text in texts.items() if model_id not in seen)

    lines: list[str] = []
    chars = cut = 0
    for level, text in ordered[:MAX_DIAGRAM_NODES]:
        shown = text if len(text) <= MAX_DIAGRAM_NODE_CHARS else text[:MAX_DIAGRAM_NODE_CHARS - 1] + "\u2026"
        cut += shown is not text
        line = "  " * level + "- " + shown
        chars += len(line) + 1
        if chars > MAX_DIAGRAM_CHARS:
            break
        lines.append(line)
    return lines, len(ordered), cut


def _order(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0


def _point_text(point: Any) -> str:  # noqa: ANN401
    """A node's text: its paragraphs' runs and fields, a line break (Shift+Enter) read as a space."""
    paragraphs = []
    for paragraph in point.iterfind(f"{_DGM}t/{_A}p"):
        parts = [
            " " if child.tag == f"{_A}br" else "".join(t.text or "" for t in child.iter(f"{_A}t"))
            for child in paragraph
            if child.tag in (f"{_A}r", f"{_A}fld", f"{_A}br")
        ]
        if text := " ".join("".join(parts).split()):
            paragraphs.append(text)
    return " ".join(paragraphs)
