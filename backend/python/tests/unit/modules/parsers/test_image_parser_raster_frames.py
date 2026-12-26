"""TIFF, BMP and GIF reach a vision model as PNG: one image block per TIFF frame, the first frame of a GIF."""
from __future__ import annotations

import base64
import io
import logging
from unittest.mock import MagicMock

import pytest
from PIL import Image

from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.modules.ocr.limits import MAX_PAGE_MPIXELS_ENV, MAX_PAGES_ENV
from app.modules.parsers.image_parser.image_parser import ImageParser
from app.modules.transformers.image_description import (
    DEFAULT_MAX_IMAGES_PER_RECORD,
    MAX_IMAGES_ENV_VAR,
)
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


def test_frames_stop_at_the_ocr_page_cap_whether_or_not_they_are_kept(
    parser: ImageParser, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TIFF of frames over the pixel cap is not walked to its end: the walk stops at the page cap the OCR route
    stops at, counting skipped frames too."""
    monkeypatch.setenv(MAX_PAGE_MPIXELS_ENV, "1")
    monkeypatch.setenv(MAX_PAGES_ENV, "2")
    small = Image.new("RGB", (40, 30), _COLOURS[0])
    big = Image.new("RGB", (1200, 1000), _COLOURS[1])  # 1.2 MP
    with pytest.raises(DocumentProcessingError):
        parser.parse_image(_encoded("TIFF", [big, big, small]), "tiff")
    result = parser.parse_image(_encoded("TIFF", [big, small, small]), "tiff")
    assert [b.citation_metadata.page_number for b in result.blocks] == [2]


def test_a_picture_with_every_frame_over_the_cap_is_a_processing_error(
    parser: ImageParser, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(MAX_PAGE_MPIXELS_ENV, "1")
    with pytest.raises(DocumentProcessingError):
        parser.parse_image(_encoded("BMP", [Image.new("RGB", (1200, 1000))]), "bmp")


def test_a_16_bit_grey_scan_keeps_its_greys(parser: ImageParser) -> None:
    grey = Image.new("I;16", (40, 30), 0x8080)  # mid grey (0x8080 / 257 = 128); a plain 8-bit conversion clips it to white
    result = parser.parse_image(_encoded("TIFF", [grey]), "tiff")

    assert _png_pixel(result.blocks[0].data["uri"]) == (128, 128, 128)


@pytest.mark.parametrize(
    ("mode", "brightest", "grey"),
    # 12-bit scanner output in a 16-bit file (4095 is white, 2048 mid grey: 2048 * 255 / 4095); 10-bit; 8-bit values in
    # a 32-bit frame.
    [("I;16", 4095, 127), ("I;16", 1023, 127), ("I", 255, 128)],
)
def test_integer_greys_that_use_part_of_the_range_keep_their_scale(
    parser: ImageParser, mode: str, brightest: int, grey: int,
) -> None:
    """A wide integer frame is scaled by the depth its values use, not a fixed 16-bit scale that turns them black."""
    frame = Image.new(mode, (40, 30), brightest)  # the white page
    frame.putpixel((0, 0), (brightest + 1) // 2)  # one mid-grey pixel of text
    result = parser.parse_image(_encoded("TIFF", [frame]), "tiff")

    uri = result.blocks[0].data["uri"]
    with Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))) as image:
        rgb = image.convert("RGB")
        assert (rgb.getpixel((0, 0)), rgb.getpixel((20, 15))) == ((grey,) * 3, (255, 255, 255))


def test_a_large_frame_is_shrunk_to_what_indexing_keeps(parser: ImageParser) -> None:
    result = parser.parse_image(_encoded("TIFF", [Image.new("L", (4000, 100), 0)]), "tiff")

    uri = result.blocks[0].data["uri"]
    with Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))) as image:
        assert max(image.size) <= INDEX_IMAGE_LONG_EDGE_PX


@pytest.mark.parametrize(
    ("mode", "value", "grey"),
    [("I", 40000, 155), ("F", 0.6, 153)],  # 40000 / 257; 0.6 * 255
)
def test_a_32_bit_integer_or_float_grey_scan_keeps_its_greys(parser: ImageParser, mode: str, value: float, grey: int) -> None:
    """A plain 8-bit conversion clips a 32-bit integer grey to white and a float grey to black."""
    result = parser.parse_image(_encoded("TIFF", [Image.new(mode, (40, 30), value)]), "tiff")

    assert _png_pixel(result.blocks[0].data["uri"]) == (grey, grey, grey)


def test_a_float_scan_brighter_than_one_is_scaled_by_its_brightest(parser: ImageParser) -> None:
    frame = Image.new("F", (40, 30), 100_000.0)
    frame.putpixel((0, 0), 50_000.0)
    result = parser.parse_image(_encoded("TIFF", [frame]), "tiff")

    assert _png_pixel(result.blocks[0].data["uri"]) == (127, 127, 127)


def test_a_float_scan_of_a_few_hundred_is_scaled_by_its_brightest_not_turned_black(parser: ImageParser) -> None:
    """Floats have no fixed range: the 16-bit scale would turn 100.0 and 200.0 into 0."""
    frame = Image.new("F", (40, 30), 200.0)
    frame.putpixel((0, 0), 100.0)
    result = parser.parse_image(_encoded("TIFF", [frame]), "tiff")

    assert _png_pixel(result.blocks[0].data["uri"]) == (127, 127, 127)


@pytest.mark.parametrize(("fmt", "extension"), [("GIF", "gif"), ("TIFF", "tiff")])
def test_a_transparent_picture_is_read_on_white(parser: ImageParser, fmt: str, extension: str) -> None:
    """Transparent pixels became black, so dark text drawn on them was lost; they are put on white, as on the OCR route."""
    frame = Image.new("RGBA", (40, 30), (0, 0, 0, 0))
    frame.putpixel((5, 5), (0, 0, 0, 255))
    if fmt == "GIF":
        frame = frame.convert("P", palette=Image.Palette.ADAPTIVE)
        frame.info["transparency"] = frame.getpixel((0, 0))
    buffer = io.BytesIO()
    frame.save(buffer, format=fmt, **({"transparency": frame.info["transparency"]} if fmt == "GIF" else {}))
    result = parser.parse_image(buffer.getvalue(), extension)

    uri = result.blocks[0].data["uri"]
    with Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))) as image:
        assert "A" not in image.mode and "transparency" not in image.info
        assert image.convert("RGB").getpixel((0, 0)) == (255, 255, 255)
        assert image.convert("RGB").getpixel((5, 5)) == (0, 0, 0)


def test_frames_stop_once_the_record_image_bytes_are_used(parser: ImageParser, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.parsers.image_parser import image_parser as module

    monkeypatch.setattr(module, "INDEX_RECORD_IMAGE_BYTES", 1)  # the first frame uses the whole budget
    result = parser.parse_image(_encoded("TIFF", _frames(3)), "tiff")

    assert [b.citation_metadata.page_number for b in result.blocks] == [1]


def test_a_bilevel_scan_keeps_its_thin_strokes_when_shrunk(parser: ImageParser) -> None:
    """Shrunk as 1-bit, Pillow samples the nearest pixel and drops strokes one pixel wide; as grey they stay."""
    scan = Image.new("1", (5000, 100), 1)
    for x in range(0, 5000, 10):
        for y in range(100):
            scan.putpixel((x, y), 0)
    result = parser.parse_image(_encoded("TIFF", [scan]), "tiff")

    uri = result.blocks[0].data["uri"]
    with Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))) as image:
        assert image.convert("L").getextrema()[0] < 200


def test_a_large_frame_is_shrunk_before_it_is_encoded(parser: ImageParser, monkeypatch: pytest.MonkeyPatch) -> None:
    """Encoding the full frame as PNG, only for indexing to decode and shrink it again, costs time on every page."""
    from app.modules.parsers.image_parser import image_parser as module

    sizes: list[tuple[int, int]] = []

    def spy(uri: str) -> str:
        with Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1]))) as image:
            sizes.append(image.size)
        return uri

    monkeypatch.setattr(module, "fit_image_for_index", spy)
    parser.parse_image(_encoded("TIFF", [Image.new("L", (4000, 100), 0)]), "tiff")

    assert sizes == [(INDEX_IMAGE_LONG_EDGE_PX, 50)]


def _tiff_header_only(width: int, height: int) -> bytes:
    """A TIFF whose one frame claims width x height (8-bit grey) and holds a 16-byte strip: tiny file, huge decode."""
    import struct

    entries = [
        (256, 4, width), (257, 4, height), (258, 3, 8), (259, 3, 1),
        (262, 3, 1), (273, 4, 8), (277, 3, 1), (278, 4, height), (279, 4, 16),
    ]
    out = b"II*\x00" + struct.pack("<I", 24) + b"\x00" * 16 + struct.pack("<H", len(entries))
    for tag, kind, value in entries:
        out += struct.pack("<HHI", tag, kind, 1) + (struct.pack("<HH", value, 0) if kind == 3 else struct.pack("<I", value))
    return out + struct.pack("<I", 0)


@pytest.mark.parametrize(("content", "extension"), [
    (_tiff_header_only(100_000, 100_000), "tif"),  # Pillow's own bomb guard
    (_tiff_header_only(8_000, 7_500), "tiff"),  # 60 MP: over the page pixel cap, never decoded
    (b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF", "tif"),
    (b"<html><body>not a picture</body></html>", "tiff"),
    (b"", "tif"),
])
def test_a_planted_or_mislabelled_picture_is_a_processing_error(parser: ImageParser, content: bytes, extension: str) -> None:
    with pytest.raises(DocumentProcessingError):
        parser.parse_image(content, extension)


def test_a_png_named_tif_is_read_as_the_png_it_is(parser: ImageParser) -> None:
    result = parser.parse_image(_encoded("PNG", _frames(1)), "tif")

    assert _png_pixel(result.blocks[0].data["uri"]) == _COLOURS[0]


def test_a_thousand_frame_tiff_keeps_only_the_frames_one_record_may_describe(parser: ImageParser) -> None:
    frames = [Image.new("L", (8, 8), 0) for _ in range(1000)]
    result = parser.parse_image(_encoded("TIFF", frames), "tiff")

    assert [b.citation_metadata.page_number for b in result.blocks] == list(range(1, DEFAULT_MAX_IMAGES_PER_RECORD + 1))


def test_a_tiff_whose_frames_point_at_each_other_ends(parser: ImageParser) -> None:
    """Two IFDs that link to each other: the frame walk stops instead of looping."""
    import struct

    data = bytearray(_encoded("TIFF", [Image.new("L", (8, 8), 0), Image.new("L", (8, 8), 255)]))
    first = struct.unpack("<I", data[4:8])[0]
    count = struct.unpack("<H", data[first:first + 2])[0]
    second = struct.unpack("<I", data[first + 2 + 12 * count:first + 6 + 12 * count])[0]
    count2 = struct.unpack("<H", data[second:second + 2])[0]
    data[second + 2 + 12 * count2:second + 6 + 12 * count2] = struct.pack("<I", first)
    result = parser.parse_image(bytes(data), "tiff")

    assert [b.citation_metadata.page_number for b in result.blocks] == [1, 2]
