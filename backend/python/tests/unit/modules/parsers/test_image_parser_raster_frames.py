"""TIFF, BMP and GIF reach a vision model as PNG: one image block per TIFF frame, the first frame of a GIF."""
from __future__ import annotations

import base64
import io
import logging
from unittest.mock import MagicMock

import pytest
from PIL import Image

from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.ocr.limits import MAX_PAGE_MPIXELS_ENV
from app.modules.parsers.image_parser.image_parser import ImageParser
from app.modules.transformers.image_description import MAX_IMAGES_ENV_VAR
from app.utils.image_utils import INDEX_IMAGE_LONG_EDGE_PX

_COLOURS = ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0))


def _frames(count: int) -> list[Image.Image]:
    return [Image.new("RGB", (40, 30), colour) for colour in _COLOURS[:count]]


def _encoded(fmt: str, frames: list[Image.Image]) -> bytes:
    buffer = io.BytesIO()
    frames[0].save(buffer, format=fmt, save_all=len(frames) > 1, append_images=frames[1:])
    return buffer.getvalue()


def _png_pixel(uri: str) -> tuple[int, ...]:
    assert uri.startswith("data:image/png;base64,")
    with Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))) as image:
        assert image.format == "PNG"
        return image.convert("RGB").getpixel((0, 0))


@pytest.fixture
def parser() -> ImageParser:
    return ImageParser(MagicMock())


@pytest.mark.parametrize("extension", ["tiff", "tif", "TIF"])
def test_each_tiff_frame_is_a_png_block_cited_by_its_page(parser: ImageParser, extension: str) -> None:
    result = parser.parse_image(_encoded("TIFF", _frames(3)), extension)

    assert [b.index for b in result.blocks] == [0, 1, 2]
    assert [b.citation_metadata.page_number for b in result.blocks] == [1, 2, 3]
    assert [_png_pixel(b.data["uri"]) for b in result.blocks] == list(_COLOURS[:3])


@pytest.mark.parametrize(("fmt", "extension"), [("BMP", "bmp"), ("GIF", "gif")])
def test_a_bmp_or_gif_is_one_png_block(parser: ImageParser, fmt: str, extension: str) -> None:
    frames = _frames(3 if fmt == "GIF" else 1)  # an animated GIF keeps its first frame only
    result = parser.parse_image(_encoded(fmt, frames), extension)

    assert len(result.blocks) == 1
    assert _png_pixel(result.blocks[0].data["uri"]) == _COLOURS[0]


@pytest.mark.parametrize("extension", ["tiff", "bmp", "gif"])
def test_corrupt_bytes_raise_a_processing_error(parser: ImageParser, extension: str) -> None:
    with pytest.raises(DocumentProcessingError):
        parser.parse_image(b"II*\x00 this is not a picture", extension)


def test_frames_past_the_per_record_image_cap_are_not_kept(
    parser: ImageParser, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(MAX_IMAGES_ENV_VAR, "2")
    result = parser.parse_image(_encoded("TIFF", _frames(4)), "tiff")

    assert [b.citation_metadata.page_number for b in result.blocks] == [1, 2]


def test_a_decompression_bomb_is_refused(parser: ImageParser, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)  # a 40x30 frame is past twice this
    with pytest.raises(DocumentProcessingError):
        parser.parse_image(_encoded("TIFF", _frames(1)), "tiff")


def _damage_frame(tiff: bytes, page: int) -> bytes:
    """``tiff`` (deflate-compressed) with the strip of frame ``page`` (1-based) overwritten."""
    data = bytearray(tiff)
    with Image.open(io.BytesIO(tiff)) as image:
        image.seek(page - 1)
        offset, length = image.tag_v2[273][0], image.tag_v2[279][0]
    data[offset:offset + length] = bytes(b ^ 0xFF for b in data[offset:offset + length])
    return bytes(data)


def _deflated_tiff(frames: list[Image.Image]) -> bytes:
    buffer = io.BytesIO()
    frames[0].save(buffer, format="TIFF", save_all=True, append_images=frames[1:], compression="tiff_deflate")
    return buffer.getvalue()


def test_a_damaged_later_frame_keeps_the_frames_read_before_it(
    parser: ImageParser, caplog: pytest.LogCaptureFixture,
) -> None:
    tiff = _damage_frame(_deflated_tiff(_frames(4)), page=3)
    parser.logger = logging.getLogger("image-parser-test")
    with caplog.at_level(logging.WARNING, logger="image-parser-test"):
        result = parser.parse_image(tiff, "tiff")

    assert [b.citation_metadata.page_number for b in result.blocks] == [1, 2]
    assert [_png_pixel(b.data["uri"]) for b in result.blocks] == list(_COLOURS[:2])
    assert any("frame 3" in r.getMessage() for r in caplog.records)


def test_a_damaged_first_frame_is_a_processing_error(parser: ImageParser) -> None:
    with pytest.raises(DocumentProcessingError):
        parser.parse_image(_damage_frame(_deflated_tiff(_frames(2)), page=1), "tiff")


def test_a_frame_over_the_page_pixel_cap_is_skipped_and_the_rest_keep_their_page(
    parser: ImageParser, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(MAX_PAGE_MPIXELS_ENV, "1")
    small = Image.new("RGB", (40, 30), _COLOURS[0])
    big = Image.new("RGB", (1200, 1000), _COLOURS[1])  # 1.2 MP
    result = parser.parse_image(_encoded("TIFF", [small, big, small]), "tiff")

    assert [b.citation_metadata.page_number for b in result.blocks] == [1, 3]


def test_a_picture_with_every_frame_over_the_cap_is_a_processing_error(
    parser: ImageParser, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(MAX_PAGE_MPIXELS_ENV, "1")
    with pytest.raises(DocumentProcessingError):
        parser.parse_image(_encoded("BMP", [Image.new("RGB", (1200, 1000))]), "bmp")


def test_a_16_bit_grey_scan_keeps_its_greys(parser: ImageParser) -> None:
    grey = Image.new("I;16", (40, 30), 0x8000)  # mid grey; a plain 8-bit conversion clips it to white
    result = parser.parse_image(_encoded("TIFF", [grey]), "tiff")

    assert _png_pixel(result.blocks[0].data["uri"]) == (128, 128, 128)


def test_a_large_frame_is_shrunk_to_what_indexing_keeps(parser: ImageParser) -> None:
    result = parser.parse_image(_encoded("TIFF", [Image.new("L", (4000, 100), 0)]), "tiff")

    uri = result.blocks[0].data["uri"]
    with Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))) as image:
        assert max(image.size) <= INDEX_IMAGE_LONG_EDGE_PX
