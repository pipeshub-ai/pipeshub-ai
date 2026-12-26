"""Pictures read by the real cpu chain (``ocr.images``): a PNG, a JPEG, a WebP, a two-page TIFF and a blank one."""

from __future__ import annotations

import io
import logging

import pytest
from PIL import Image

from app.modules.ocr.cpu_chain import CpuOcrProvider
from app.modules.ocr.images import read_image
from app.modules.ocr.limits import OcrLimits
from tests.unit.modules.ocr.real_tools.scoring import recall
from tests.unit.modules.ocr.samples import SCAN_LINES, scan_image

pytestmark = pytest.mark.timeout(300)

LOG = logging.getLogger("test.ocr.images.real")
SECOND = ["PURCHASE ORDER 55810", "Twelve pressure gauges at 14.50 EUR each"]


def _saved(frames: list[Image.Image], fmt: str) -> bytes:
    out = io.BytesIO()
    frames[0].save(out, format=fmt, save_all=len(frames) > 1, append_images=frames[1:], dpi=(200, 200))
    return out.getvalue()


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
async def test_a_scanned_picture_is_read(fmt: str) -> None:
    read = await read_image(_saved([scan_image(SCAN_LINES)], fmt), CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert read.skipped == {}
    assert recall("\n".join(SCAN_LINES), read.text) >= 0.9, read.text


async def test_both_pages_of_a_tiff_are_read() -> None:
    tiff = _saved([scan_image(SCAN_LINES), scan_image(SECOND)], "TIFF")

    read = await read_image(tiff, CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert len(read.texts) == 2
    assert recall("\n".join(SECOND), read.texts[1]) >= 0.9, read.texts[1]


async def test_a_blank_picture_has_no_text() -> None:
    read = await read_image(_saved([Image.new("L", (1200, 800), 255)], "PNG"), CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert read.text.strip() == ""


async def test_a_phone_photo_stored_sideways_is_read_upright() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6  # the viewer turns it 90 degrees clockwise
    stored = scan_image(SCAN_LINES).convert("RGB").transpose(Image.Transpose.ROTATE_90)
    out = io.BytesIO()
    stored.save(out, format="JPEG", exif=exif.tobytes(), quality=92)

    read = await read_image(out.getvalue(), CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert recall("\n".join(SCAN_LINES), read.text) >= 0.9, read.text


async def test_text_on_a_transparent_background_is_read() -> None:
    scan = scan_image(SCAN_LINES).convert("L")
    picture = Image.new("RGBA", scan.size, (0, 0, 0, 0))
    picture.putalpha(scan.point(lambda v: 255 - v))  # black text, everything else transparent

    read = await read_image(_saved([picture], "PNG"), CpuOcrProvider(OcrLimits()), OcrLimits(), LOG)

    assert recall("\n".join(SCAN_LINES), read.text) >= 0.9, read.text
