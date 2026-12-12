"""Pictures (PNG, JPEG, WebP, multi-page TIFF) read by the org's local OCR provider in a Private AI mode.

A picture becomes a PDF of one page per frame, in a parse worker, inside the same ``OCR_MAX_CONCURRENT`` slots as the
reading and within the OCR jobs' memory budget (``OCR_MEMORY_MB`` of resident growth, checked between frames). The
pixel cap (``OCR_MAX_PAGE_MPIXELS``) bounds the whole picture, not one frame: each frame's size is read from its header
before it is decoded, and decoding stops at the first frame that would take the picture past the cap (an animated
picture of many large frames is a few bytes).
Frames past ``OCR_MAX_PAGES`` are not read. Each frame is turned upright (EXIF orientation), put on white where it is
transparent, brought to 8 bits, and scaled to the OCR raster size (``OCR_MAX_OCR_IMAGE_MPIXELS``) as it is read, so
at most the frames that fit are held, each at that size. The provider then reads the PDF as it reads scanned pages.
Nothing here merges or judges engine output: the provider's result is used as it is.
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from app.config.file_types import FILE_TYPES, Route, by_mime
from app.modules.ocr.pipeline import _document_slot, _in_worker
from app.modules.ocr.result import MEMORY_LIMIT

if TYPE_CHECKING:
    import logging

    from app.modules.ocr.limits import OcrLimits
    from app.modules.ocr.provider import OcrProvider

# The picture types the local OCR route reads (file-type keys and extensions), from the file-type registry: the
# raster types the image route takes (SVG is drawn, not scanned), and TIFF, whose frames are pages.
OCR_IMAGE_TYPES: Final = frozenset(
    name
    for file_type in (*(t for t in FILE_TYPES if t.route is Route.IMAGE and t.key != "svg"), by_mime("image/tiff"))
    if file_type is not None
    for name in (file_type.key, *file_type.extensions)
)
# Frame reasons that come from the caps rather than from reading.
CAP_REASONS: Final = frozenset({"image_too_large", "page_cap", "pixel_budget", "image_too_wide", MEMORY_LIMIT})
# PDF page resolution of a frame: the renderer reads it back at the frame's own pixel size.
_FRAME_DPI: Final = 300
# The longest side a PDF page image may have (the JPEG encoder's limit is 65,535).
MAX_SIDE_PX: Final = 65_000


class UnreadableImageError(ValueError):
    """The bytes are not a picture the imaging library can open."""


@dataclass(frozen=True)
class ImageText:
    frames: int
    # The text of each frame that was read, in frame order ("" for a frame with no text).
    texts: tuple[str, ...] = ()
    # 1-based frame -> why it was not read ("image_too_large", "page_cap", or the provider's reason).
    skipped: dict[int, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return "\n\n".join(t for t in self.texts if t.strip())


def _ocr_ready(picture: Any, max_ocr_mpixels: float) -> Any:  # noqa: ANN401 - PIL images
    """The current frame of ``picture`` as an upright 8-bit RGB image on white, no larger than the OCR raster."""
    from PIL import Image, ImageOps

    frame = ImageOps.exif_transpose(picture) or picture.copy()
    if frame.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I"):
        # 16-bit grey: scale to 8 bits, so text and background keep their contrast instead of clipping to white.
        frame = frame.convert("I").point(lambda v: v * (1 / 257)).convert("L")
    if frame.mode in ("RGBA", "LA", "PA") or (frame.mode == "P" and "transparency" in frame.info):
        rgba = frame.convert("RGBA")
        frame = Image.alpha_composite(Image.new("RGBA", rgba.size, (255, 255, 255, 255)), rgba)
    frame = frame.convert("RGB")
    pixels = frame.width * frame.height
    limit = max_ocr_mpixels * 1_000_000
    if pixels > limit:
        scale = math.sqrt(limit / pixels)
        frame = frame.resize((max(1, int(frame.width * scale)), max(1, int(frame.height * scale))))
    return frame


def frames_as_pdf(
    image: bytes, max_pages: int, max_page_mpixels: float, max_ocr_mpixels: float = 9.0, memory_bytes: int | None = None,
) -> tuple[bytes | None, list[int], dict[int, str], int]:
    """``(pdf, frame numbers in it, skipped frames, frame count)``. Module level: it runs in a parse worker.

    ``max_page_mpixels`` bounds the picture's frames together; a frame past it, and every frame after it, is
    ``pixel_budget``. A frame over it alone is ``image_too_large``, one longer than ``MAX_SIDE_PX`` on a side
    ``image_too_wide`` (in an animated picture, with every frame after it), one past ``max_pages`` ``page_cap``. Once
    resident memory has grown by more than ``memory_bytes`` the rest are ``memory_limit``, as are frames whose
    allocation fails."""
    from PIL import Image

    from app.utils.process_hardening import is_memory_failure, resident_budget

    budget = max_page_mpixels * 1_000_000
    skipped: dict[int, str] = {}
    frames: list[Any] = []
    kept: list[int] = []
    count = 1
    # Resident growth, never an address-space limit: that starves the other threads of the process.
    over_budget = resident_budget(memory_bytes)
    try:
        with Image.open(io.BytesIO(image)) as picture:
            count = getattr(picture, "n_frames", 1)
            # The frames of an animated PNG or WebP share one canvas (a TIFF's pages each have their own size), so one
            # frame over a cap means all are; reading on would decode each to composite the next.
            one_canvas = picture.format in ("PNG", "WEBP")
            used = 0
            for index in range(count):
                number = index + 1
                if index >= max_pages:
                    skipped.update(dict.fromkeys(range(number, count + 1), "page_cap"))
                    break
                # seek reads the frame's header (and at most one frame of an animated picture); its pixels come later
                picture.seek(index)
                pixels = picture.width * picture.height
                over = "image_too_large" if pixels > budget else "image_too_wide" if max(picture.size) > MAX_SIDE_PX else None
                if over:
                    skipped.update(dict.fromkeys(range(number, count + 1) if one_canvas else [number], over))
                    if one_canvas:
                        break
                    continue
                if used + pixels > budget:
                    skipped.update(dict.fromkeys(range(number, count + 1), "pixel_budget"))
                    break
                if over_budget():
                    skipped.update(dict.fromkeys(range(number, count + 1), MEMORY_LIMIT))
                    break
                used += pixels
                try:
                    frames.append(_ocr_ready(picture, max_ocr_mpixels))
                except Exception as exc:
                    if not is_memory_failure(exc):
                        raise
                    skipped.update(dict.fromkeys(range(number, count + 1), MEMORY_LIMIT))
                    break
                kept.append(number)
    except Image.DecompressionBombError:
        return None, [], {1: "image_too_large"}, 1
    except MemoryError:
        # opening it (reading frames catches its own)
        return None, [], {1: MEMORY_LIMIT}, 1
    except (OSError, ValueError, SyntaxError, EOFError) as exc:
        if not frames:
            raise UnreadableImageError(type(exc).__name__) from None
        # a damaged later frame: the frames read so far are kept, the rest listed as not read
        skipped.update({n: "not_read" for n in range(1, count + 1) if n not in kept and n not in skipped})
    if not frames:
        return None, [], skipped, count
    out = io.BytesIO()
    frames[0].save(out, format="PDF", save_all=True, append_images=frames[1:], resolution=_FRAME_DPI)
    return out.getvalue(), kept, skipped, count


async def read_image(image: bytes, provider: OcrProvider, limits: OcrLimits, logger: logging.Logger) -> ImageText:
    """The text ``provider`` reads in each frame of ``image``, within ``limits``."""
    # A picture's engine is a document's: it is admitted as one (a slot, the container-wide job slot and the memory
    # its engine takes, promised until it is done), before the conversion, which decodes the frames, the largest
    # memory use on this route.
    async with _document_slot(limits) as slot:
        if not await slot.admit():  # no slot the container can give, or the memory is not free: nothing is decoded
            # Refused before it was opened, so its frame count is not known: the log says so (no ``frames``), and the
            # result stands for the whole image as one unit, which is what its caller (``events/processor.py``) reads:
            # nothing read, and the reason.
            logger.info("ocr.image", extra={"frames_read": 0, "refused": MEMORY_LIMIT})
            return ImageText(1, (), {1: MEMORY_LIMIT})
        pdf, kept, skipped, count = await _in_worker(  # type: ignore[misc]
            frames_as_pdf, image, limits.max_pages, limits.max_page_mpixels, limits.max_ocr_mpixels,
            limits.memory_bytes, label="ocr-image", size=len(image),
        )
        if not kept or pdf is None:
            logger.info("ocr.image", extra={"frames": count, "frames_read": 0, "frames_skipped": len(skipped)})
            return ImageText(count, (), skipped)
        pages = list(range(1, len(kept) + 1))
        result = await provider.recognize(pdf, pages, timeout_s=limits.deadline_for(len(pages)))
    reasons = dict(result.unread)
    for number in result.failed_pages:
        reasons.setdefault(number, "not_read")
    texts = []
    for page_number, frame in zip(pages, kept):
        page = result.page(page_number)
        texts.append(page.text if page is not None else "")
        if page_number in reasons:
            skipped[frame] = reasons[page_number]
    logger.info(
        "ocr.image",
        extra={"frames": count, "frames_read": len(kept), "frames_skipped": len(skipped),
               "ocr_backend": result.identity.backend},
    )
    return ImageText(count, tuple(texts), skipped)
