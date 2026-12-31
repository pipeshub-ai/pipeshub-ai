"""Docling's Word backend, with each native chart's cached data made safe for the one table Docling keeps of it.

Docling keeps a Word chart as a table whose first column is shared by every series, holding the raw cached numbers. Two
things are lost there that only the chart part knows, so they are settled in the part, in memory, before Docling reads it:

- dates are stored as serial numbers: categories (and X values) shown as dates are rewritten as ISO dates;
- each series of an XY chart has its own X values: when they differ, the cached points are dropped, so the chart is noted
  as unread (``unread_pictures.py``) and no Y value is indexed beside another series' X.

Imported only where a converter is built: the module loads Docling.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from docling.backend.mspowerpoint_backend import _serial_to_iso
from docling.backend.msword_backend import MsWordDocumentBackend
from lxml import etree

from app.modules.parsers.pptx.chart_smartart import (
    _NS,
    _XML_PARSER,
    _XY_PLOTS,
    _dates,
    _xp,
)

if TYPE_CHECKING:
    from docling_core.types.doc.document import DoclingDocument

logger = logging.getLogger(__name__)

_C = f"{{{_NS['c']}}}"
_CHART_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.drawingml.chart+xml"
_AS_TEXT = {f"{_C}numRef": f"{_C}strRef", f"{_C}numCache": f"{_C}strCache", f"{_C}numLit": f"{_C}strLit"}


class ChartDataWordBackend(MsWordDocumentBackend):
    def convert(self) -> DoclingDocument:
        if self.docx_obj is not None:
            prepare_charts(self.docx_obj.part.package)
        return super().convert()


def prepare_charts(package: Any) -> None:  # noqa: ANN401 - a python-docx package
    """Rewrite the package's chart parts in memory where Docling's table would misstate them."""
    for part in package.iter_parts():
        if part.content_type != _CHART_CONTENT_TYPE:
            continue
        try:
            fixed = prepared_chart(part.blob)
        except MemoryError:
            raise
        except Exception as exc:  # one malformed chart never fails the document
            logger.warning("docx.chart_prepare_skipped", extra={"error_type": type(exc).__name__})
            continue
        if fixed is not None:
            part._blob = fixed  # python-docx has no setter; a chart is a plain part, which serves these bytes


def prepared_chart(blob: bytes) -> bytes | None:
    """The chart part to read in place of *blob*, or None when it can be read as it is."""
    root = etree.fromstring(blob, _XML_PARSER)
    plots = _xp(root, "./c:chart/c:plotArea/*[c:ser]")
    if any(etree.QName(plot).localname in _XY_PLOTS for plot in plots) and _x_values_differ(plots):
        for point in _xp(root, "./c:chart/c:plotArea/*/c:ser/*[self::c:cat or self::c:val or self::c:xVal or self::c:yVal]//c:pt"):
            point.getparent().remove(point)
        return etree.tostring(root)
    date1904 = any(flag.get("val", "1") in ("1", "true") for flag in _xp(root, "./c:date1904"))
    changed = False
    for plot in plots:
        axis = _x_axis(plot)
        if axis is None:
            continue
        for source in _xp(plot, "./c:ser/c:cat | ./c:ser/c:xVal"):
            if _xp(source, "./c:numRef | ./c:numLit") and _dates(axis, source):
                _write_dates(source, date1904=date1904)
                changed = True
    return etree.tostring(root) if changed else None


def _points(series: Any, tags: str) -> dict[str, str]:  # noqa: ANN401
    points = _xp(series, " | ".join(f"./{tag}//c:pt" for tag in tags.split()))
    return {point.get("idx"): point.findtext(f"{_C}v") or "" for point in points}


def _x_values_differ(plots: list[Any]) -> bool:
    """Whether a series has a value whose X is not the one the shared column shows (the first series' that has any)."""
    series = [ser for plot in plots for ser in _xp(plot, "./c:ser")]
    own = [_points(ser, "c:cat c:xVal") for ser in series]
    shared = next((points for points in own if points), {})
    return any(
        points.get(idx) != shared.get(idx)
        for ser, points in zip(series, own, strict=True) for idx in _points(ser, "c:val c:yVal")
    )


def _x_axis(plot: Any) -> Any:  # noqa: ANN401
    """The axis a plot's categories or X values stand on; None for a plot without one (a pie)."""
    ids = set(_xp(plot, "./c:axId/@val"))
    found = _xp(plot.getparent(), "./c:catAx | ./c:dateAx | ./c:valAx[c:axPos/@val = 'b' or c:axPos/@val = 't']")
    if etree.QName(plot).localname not in _XY_PLOTS:
        found = [axis for axis in found if axis.tag != f"{_C}valAx"]
    return next((axis for axis in found if ids & set(_xp(axis, "./c:axId/@val"))), None)


def _write_dates(source: Any, *, date1904: bool) -> None:  # noqa: ANN401
    """The source's cached serial numbers as ISO dates, held as text the way a named category is."""
    for value in _xp(source, ".//c:pt/c:v"):
        if value.text:
            value.text = _serial_to_iso(value.text, date1904)
    for code in _xp(source, ".//c:formatCode"):
        code.getparent().remove(code)
    for element in list(source.iter(*_AS_TEXT)):
        element.tag = _AS_TEXT[element.tag]
