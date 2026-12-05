"""Caps checked before any page is rasterised: the page count, and the pixels of each page's images together.

Pixel sizes come from the image dictionaries, so a decompression bomb (a 300 KB file that inflates to gigabytes)
is refused in milliseconds without being decoded. The cap is on a page's images together, not on its largest one: a
page renders with all its images decoded at once, so forty images each under the cap cost forty times one. Run in a
parse worker.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

# How deep into nested form XObjects a page's objects are walked. pdfium stops loading nested forms at 40 levels and
# never loads a form inside itself, so this sees every object it loaded: an image under a few wrapping forms is
# neither missed by the detector (a page read as blank) nor left out of the pixel cap.
MAX_FORM_DEPTH: Final = 64


@dataclass(frozen=True)
class Preflight:
    page_count: int
    # 1-based pages that may be read.
    allowed: tuple[int, ...]
    # 1-based page -> why it is not read ("page_cap", "image_too_large", "unreadable_page").
    skipped: dict[int, str] = field(default_factory=dict)


def preflight(pdf: bytes | str, max_pages: int, max_page_mpixels: float, candidates: list[int] | None = None) -> Preflight:
    """Which of ``candidates`` (default: every page) may be OCR'd under the caps. Module level: it runs in a worker."""
    import pypdfium2
    import pypdfium2.raw as pdfium_c

    document = pypdfium2.PdfDocument(pdf)
    try:
        total = len(document)
        wanted = sorted(set(candidates)) if candidates is not None else list(range(1, total + 1))
        allowed: list[int] = []
        skipped: dict[int, str] = {}
        limit = max_page_mpixels * 1_000_000
        for number in wanted:
            if not 1 <= number <= total:
                continue
            if len(allowed) >= max_pages:
                skipped[number] = "page_cap"
                continue
            try:
                page = document[number - 1]
                try:
                    pixels = 0
                    for obj in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=MAX_FORM_DEPTH):
                        width, height = obj.get_px_size()
                        pixels += int(width) * int(height)
                finally:
                    page.close()
            except Exception:
                skipped[number] = "unreadable_page"
                continue
            if pixels > limit:
                skipped[number] = "image_too_large"
            else:
                allowed.append(number)
        return Preflight(total, tuple(allowed), skipped)
    finally:
        document.close()
