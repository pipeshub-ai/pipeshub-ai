"""Docling's Word backend, plus the text of native charts, so a chart's values are indexed and citable.

Docling keeps a native chart as a picture without an image, which indexing skips, with one table of its raw cached numbers:
dates are serial numbers there, and every series of an XY chart stands beside the first one's X values. So the table is not
used. This backend adds the text the PowerPoint reader makes of the same chart XML (``pptx/chart_smartart.py``) after the
picture, where the chart stands in the document.

A chart without text to add (no cached values, or one that cannot be read) loses Docling's chart description, so that it
counts as a picture that could not be read and the record says so (``unread_pictures.py``).

Imported only where a converter is built: the module loads Docling.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from docling.backend.msword_backend import MsWordDocumentBackend
from docling_core.types.doc import DocItemLabel
from lxml import etree
from pptx.chart.chart import Chart
from pptx.oxml import parse_xml

from app.modules.parsers.pptx.chart_smartart import _xp, chart_text

if TYPE_CHECKING:
    from docling_core.types.doc.document import DoclingDocument, RefItem

logger = logging.getLogger(__name__)


class ChartTextWordBackend(MsWordDocumentBackend):
    def _handle_chart(self, doc: DoclingDocument, chart_el: Any) -> RefItem | None:  # noqa: ANN401 - Docling's
        ref = super()._handle_chart(doc, chart_el)
        if ref is None:
            return None
        picture = ref.resolve(doc)
        texts = self._chart_texts(chart_el)
        for text in texts:
            doc.add_text(
                label=DocItemLabel.TEXT, text=text, parent=picture.parent.resolve(doc) if picture.parent else None,
                content_layer=picture.content_layer,
            )
        if not texts:
            picture.meta = None
        return ref

    def _chart_texts(self, chart_el: Any) -> list[str]:  # noqa: ANN401
        try:
            root = self._resolve_chart_root(chart_el)
            if root is None or not _xp(root, ".//c:val//c:v | .//c:yVal//c:v"):
                return []
            # python-pptx's own element classes, which the reader works on: the chart XML is the same in both formats.
            return chart_text(Chart(parse_xml(etree.tostring(root)), None), None)
        except MemoryError:
            raise
        except Exception as exc:  # one unreadable chart never fails the document
            logger.warning("docx.chart_text_skipped", extra={"error_type": type(exc).__name__})
            return []
