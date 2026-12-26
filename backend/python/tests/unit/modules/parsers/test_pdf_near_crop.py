"""``_crop`` returns exactly what ``page.crop(bbox, strict=False)`` does, only faster.

Found on the 696-page RISC-V unprivileged manual: each table is cropped once per row
to read that row's words, and every crop clipped every object on the page.
"""

from __future__ import annotations

import io
import math
from unittest.mock import patch

import pdfplumber
from hypothesis import given, settings
from hypothesis import strategies as st
from pdfplumber import utils as pdfplumber_utils
from pdfplumber.page import CroppedPage
from reportlab.pdfgen import canvas

from app.modules.parsers.pdf import opencv_layout_analyzer as oa

PAGE_W, PAGE_H = 200.0, 200.0


class _Page:
    """A page stand-in that, like pdfplumber's Page, is hashable and weakly referenceable."""

    def __init__(self, **attrs: object) -> None:
        self.__dict__.update(attrs)

_coord = st.one_of(
    st.floats(min_value=-20, max_value=220, allow_nan=False),
    st.sampled_from([0.0, 50.0, 100.0, 150.0, 200.0]),  # land exactly on crop edges
)


@st.composite
def _obj(draw) -> dict:
    x0, x1 = sorted((draw(_coord), draw(_coord)))
    top, bottom = sorted((draw(_coord), draw(_coord)))
    if draw(st.booleans()):
        x1 = x0  # zero width: kept by crop only when it has height inside the box
    return {"x0": x0, "x1": x1, "top": top, "bottom": bottom, "doctop": top, "text": "a"}


def _parent(objects: dict[str, list[dict]]) -> _Page:
    """The attributes ``CroppedPage`` reads from its parent page."""
    return _Page(
        root_page=None, pdf=None, page_obj=None, page_number=1, initial_doctop=0, rotation=0,
        mediabox=(0, 0, PAGE_W, PAGE_H), cropbox=(0, 0, PAGE_W, PAGE_H), bbox=(0, 0, PAGE_W, PAGE_H),
        objects=objects,
    )


@settings(max_examples=300, deadline=None)
@given(st.lists(_obj(), max_size=40), st.tuples(_coord, _coord, _coord, _coord))
def test_near_objects_keep_everything_crop_and_within_keep(objs: list[dict], corners) -> None:
    x0, x1 = sorted(corners[:2])
    top, bottom = sorted(corners[2:])
    bbox = (x0, top, x1, bottom)
    near = oa._objects_near(_Page(), "char", objs, bbox)
    assert near == [o for o in objs if any(o is n for n in near)]  # a subsequence, in order
    assert pdfplumber_utils.crop_to_bbox(near, bbox) == pdfplumber_utils.crop_to_bbox(objs, bbox)
    assert pdfplumber_utils.within_bbox(near, bbox) == pdfplumber_utils.within_bbox(objs, bbox)


def test_nan_box_is_dropped_like_pdfplumber_drops_it() -> None:
    objs = [{"x0": math.nan, "x1": 10.0, "top": 0.0, "bottom": 10.0}]
    assert pdfplumber_utils.crop_to_bbox(objs, (0, 0, 20, 20)) == []
    assert oa._objects_near(_Page(), "char", objs, (0, 0, 20, 20)) == []


def test_crop_has_the_same_objects_as_pdfplumber_crop() -> None:
    chars = [{"x0": 10.0 * i, "x1": 10.0 * i + 8, "top": 40.0, "bottom": 52.0, "doctop": 40.0, "text": "w",
              "upright": True, "direction": "ltr"}
             for i in range(15)]
    rects = [{"x0": 0.0, "x1": 200.0, "top": 38.0, "bottom": 39.0, "doctop": 38.0}]
    parent = _parent({"char": chars, "rect": rects, "line": []})
    for bbox in [(25.0, 35.0, 95.0, 60.0), (0.0, 0.0, 200.0, 200.0), (300.0, 300.0, 400.0, 400.0)]:
        ours, theirs = oa._crop(parent, bbox), CroppedPage(parent, bbox, strict=False)
        assert ours.objects == theirs.objects
        assert ours.extract_words() == theirs.extract_words()


def test_a_page_whose_objects_change_is_read_again() -> None:
    page = _Page()
    first = [{"x0": 0.0, "x1": 5.0, "top": 0.0, "bottom": 5.0}]
    second = [{"x0": 100.0, "x1": 105.0, "top": 100.0, "bottom": 105.0}]
    assert oa._objects_near(page, "char", first, (0, 0, 10, 10)) == first
    assert oa._objects_near(page, "char", second, (0, 0, 10, 10)) == []


def _pdf() -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(595, 842))
    for i, y in enumerate(range(760, 560, -20)):
        c.line(72, y + 14, 520, y + 14)
        c.drawString(80, y, f"Field{i} reserved WPRI   bits {i}:{i + 3}   Machine status register")
    c.save()
    return buf.getvalue()


def test_real_page_rows_read_the_same_words() -> None:
    with pdfplumber.open(io.BytesIO(_pdf())) as pdf:
        page = pdf.pages[0]
        # Row boxes cut through glyphs, so words are split and clipped at the edges.
        for top in range(60, 300, 7):
            for x0, x1 in [(72.0, 520.0), (90.0, 300.0), (150.0, 151.0)]:
                bbox = (x0, float(top), x1, top + 13.5)
                assert oa._crop(page, bbox).extract_words() == page.crop(bbox, strict=False).extract_words()
        assert page in oa._OBJECT_BOXES


def test_extract_layout_regions_drops_the_page_entry() -> None:
    page = _Page()

    def _reads_page(p: _Page, *_args: object, **_kwargs: object) -> list:
        oa._objects_near(p, "char", [], (0, 0, 1, 1))
        assert p in oa._OBJECT_BOXES
        return []

    with patch.object(oa, "_extract_layout_regions", _reads_page):
        assert oa.extract_layout_regions(page) == []
    assert page not in oa._OBJECT_BOXES
