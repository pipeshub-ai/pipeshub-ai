"""Page images for the OCR engines, rendered by pdfium at the scan's own resolution (``tesseract.render_scale``).

Run in a parse worker. pdfium is not thread safe, so pages are rendered one at a time by the caller's thread, each
under ``PDFIUM_LOCK``.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.tesseract import image_dpi, render_scale
from app.modules.parsers.pdf.pdfium_lock import PDFIUM_LOCK

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from PIL.Image import Image

    from app.modules.ocr.limits import OcrLimits


def page_images(
    pdf: bytes, page_numbers: Sequence[int], limits: OcrLimits, deadline_s: float, *, grayscale: bool = False
) -> Iterator[tuple[int, Image | None, int]]:
    """``(page number, image, dpi)`` for each page asked for. The image is None for a page that does not exist or
    that comes after ``deadline_s``; the caller lists those as not read. Raises ``OcrBackendError`` when pdfium
    cannot open the file."""
    import pypdfium2

    started = time.monotonic()
    try:
        with PDFIUM_LOCK:
            document = pypdfium2.PdfDocument(pdf)
    except Exception as exc:
        raise OcrBackendError("pdfium could not open the PDF for OCR") from exc
    try:
        for number in page_numbers:
            # Held for one page at a time, never across a yield: the caller's engine runs without it.
            with PDFIUM_LOCK:
                missing = time.monotonic() - started > deadline_s or not 1 <= number <= len(document)
                if not missing:
                    page = document[number - 1]
                    try:
                        width_pt, height_pt = page.get_size()
                        scale = render_scale(width_pt, height_pt, limits.max_ocr_mpixels, image_dpi(page))
                        image = page.render(scale=scale, grayscale=grayscale).to_pil()
                    finally:
                        page.close()
            if missing:
                yield number, None, 0
                continue
            yield number, image if grayscale else image.convert("RGB"), round(scale * 72)
    finally:
        with PDFIUM_LOCK:
            document.close()
