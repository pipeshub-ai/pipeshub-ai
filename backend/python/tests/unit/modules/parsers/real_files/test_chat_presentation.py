"""A chat deck read by ``presentation_to_blocks``, on real decks built with python-pptx.

The function is what a parse worker runs; here it runs in the test process, which is what it does in the worker.
"""
from __future__ import annotations

import dataclasses
import io
import zipfile
from typing import TYPE_CHECKING

import pytest

from app.models.blocks import BlockType
from app.modules.parsers.pptx.chat_presentation import (
    PresentationRefused,
    package_facts,
    presentation_to_blocks,
)
from app.services.chat_attachments.presentations import CAPS
from tests.support import presentation_decks as decks

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


def _texts(container: object) -> list[str]:
    out = []
    for block in container.blocks:  # type: ignore[attr-defined]
        if block.type == BlockType.TEXT:
            out.append(block.data)
        elif block.type == BlockType.TABLE_ROW:
            out.append(block.data["row_natural_language_text"])
    return out


def _by_slide(container: object) -> dict[int, list[str]]:
    slides: dict[int, list[str]] = {}
    for block in container.blocks:  # type: ignore[attr-defined]
        text = block.data if block.type == BlockType.TEXT else (
            block.data["row_natural_language_text"] if block.type == BlockType.TABLE_ROW else f"<{block.type.value}>"
        )
        slides.setdefault(block.citation_metadata.page_number, []).append(text)
    return slides


def test_each_slide_starts_with_its_number_and_title_and_keeps_its_order() -> None:
    container = presentation_to_blocks(decks.fidelity_deck(), CAPS)

    slides = _by_slide(container)
    assert list(slides) == [1, 2, 3, 4, 5, 6, 7]
    assert [texts[0] for texts in slides.values()] == [
        "Slide 1: Quarterly review TITLE-ONE",
        "Slide 2: Numbers TITLE-TWO",
        "Slide 3: Chart TITLE-THREE",
        "Slide 4: Group TITLE-FOUR",
        "Slide 5: SmartArt TITLE-FIVE",
        "Slide 6 (hidden): Hidden TITLE-SIX",
        "Slide 7",
    ]


def test_bullets_notes_tables_charts_groups_and_smartart_all_reach_the_blocks() -> None:
    slides = _by_slide(presentation_to_blocks(decks.fidelity_deck(), CAPS))

    assert slides[1] == [
        "Slide 1: Quarterly review TITLE-ONE",
        "Revenue grew BULLET-A",
        "Costs fell BULLET-B",
        f"Speaker notes: Mention the {decks.NOTE_SENTINEL} to the board",
    ]
    assert slides[2] == ["Slide 2: Numbers TITLE-TWO", "CELL-R0C0: CELL-R1C0, CELL-R0C1: CELL-R1C1", "<image>"]
    assert slides[3] == [
        "Slide 3: Chart TITLE-THREE",
        "Chart: CHART-TITLE-Sales",
        "Category: CAT-East, SERIES-Sales: 1.5, SERIES-Costs: 0.5",
        "Category: CAT-West, SERIES-Sales: 2.5, SERIES-Costs: 0.7",
    ]
    assert slides[4] == ["Slide 4: Group TITLE-FOUR", "GROUPED-TEXT-1", "NESTED-GROUP-TEXT"]
    assert slides[5] == ["Slide 5: SmartArt TITLE-FIVE", *decks.SMARTART_SENTINELS]
    assert slides[6] == ["Slide 6 (hidden): Hidden TITLE-SIX", "HIDDEN-SLIDE-TEXT"]
    assert slides[7] == ["Slide 7", "UNTITLED-SLIDE-TEXT"]


def test_a_table_is_one_group_of_rows_on_its_slide() -> None:
    container = presentation_to_blocks(decks.fidelity_deck(), CAPS)

    tables = [group for group in container.block_groups if group.type.value == "table"]
    assert [group.citation_metadata.page_number for group in tables] == [2, 3]
    rows = [block for block in container.blocks if block.type == BlockType.TABLE_ROW]
    assert {block.parent_index for block in rows} == {tables[0].index, tables[1].index}
    assert tables[0].data["column_headers"] == ["CELL-R0C0", "CELL-R0C1"]


def test_a_table_without_a_header_row_keeps_every_row() -> None:
    from pptx import Presentation
    from pptx.util import Inches

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    table = slide.shapes.add_table(2, 2, Inches(1), Inches(1), Inches(4), Inches(1)).table
    table.first_row = False
    for r in range(2):
        for c in range(2):
            table.cell(r, c).text = f"v{r}{c}"
    out = io.BytesIO()
    deck.save(out)

    texts = _texts(presentation_to_blocks(out.getvalue(), CAPS))

    assert texts[1:] == ["Column_1: v00, Column_2: v01", "Column_1: v10, Column_2: v11"]


def test_pictures_past_the_cap_become_text_saying_where_they_were() -> None:
    caps = dataclasses.replace(CAPS, max_pictures=2)

    container = presentation_to_blocks(decks.picture_deck([decks.png(color=(i, 0, 0)) for i in range(4)]), caps)

    images = [block for block in container.blocks if block.type == BlockType.IMAGE]
    assert [block.citation_metadata.page_number for block in images] == [1, 2]
    assert "[picture on slide 3]" in _texts(container)
    assert "[picture on slide 4]" in _texts(container)
    assert all(block.data["uri"].startswith("data:image/png;base64,") for block in images)


def test_pictures_stop_at_the_byte_budget() -> None:
    pictures = [decks.noisy_jpeg(seed) for seed in range(6)]
    sizes = [
        len(next(b.data["uri"] for b in presentation_to_blocks(decks.picture_deck([p]), CAPS).blocks
                 if b.type == BlockType.IMAGE))
        for p in pictures
    ]
    caps = dataclasses.replace(CAPS, max_picture_bytes=sum(sizes[:3]) + 10)

    container = presentation_to_blocks(decks.picture_deck(pictures), caps)

    kept = [block for block in container.blocks if block.type == BlockType.IMAGE]
    assert len(kept) == 3
    assert sum(len(block.data["uri"]) for block in kept) <= caps.max_picture_bytes


def test_a_large_picture_is_downscaled_to_the_record_limits() -> None:
    import base64

    from PIL import Image

    from app.utils.image_utils import normalize_image_to_base64

    container = presentation_to_blocks(decks.picture_deck([decks.noisy_jpeg(1, size=(4000, 3000))]), CAPS)

    uri = next(block.data["uri"] for block in container.blocks if block.type == BlockType.IMAGE)
    with Image.open(io.BytesIO(base64.b64decode(normalize_image_to_base64(uri)))) as image:
        assert max(image.size) <= CAPS.picture_long_edge_px


def test_a_picture_a_model_does_not_take_is_sent_as_png() -> None:
    from PIL import Image

    bmp = io.BytesIO()
    Image.new("RGB", (20, 10), (1, 2, 3)).save(bmp, "BMP")

    container = presentation_to_blocks(decks.picture_deck([bmp.getvalue()]), CAPS)

    uri = next(block.data["uri"] for block in container.blocks if block.type == BlockType.IMAGE)
    assert uri.startswith("data:image/png;base64,")


def test_a_deck_with_a_picture_too_large_to_decode_is_refused_before_it_is_read() -> None:
    deck = decks.picture_deck([decks.png()])
    with zipfile.ZipFile(io.BytesIO(deck)) as archive:
        media = next(name for name in archive.namelist() if name.startswith("ppt/media/"))
    hostile = decks.rewrite_members(deck, {media: decks.declared_png(20_000, 20_000)})

    with pytest.raises(PresentationRefused) as refused:
        presentation_to_blocks(hostile, CAPS)

    assert refused.value.reason == "too_heavy"


def test_an_entity_expansion_bomb_is_refused_as_malformed() -> None:
    with pytest.raises(PresentationRefused) as refused:
        presentation_to_blocks(decks.billion_laughs_slide(decks.text_deck(2)), CAPS)

    assert refused.value.reason == "malformed"


def test_a_member_that_inflates_past_its_declared_size_is_refused() -> None:
    hostile = decks.lying_size_member(decks.text_deck(1), "ppt/slides/slide1.xml", b"<p:sld/>" + b" " * 5_000_000)

    with pytest.raises(PresentationRefused) as refused:
        presentation_to_blocks(hostile, CAPS)

    assert refused.value.reason == "malformed"


def test_a_package_that_declares_more_than_the_inflate_limit_is_refused_from_its_directory() -> None:
    caps = dataclasses.replace(CAPS, max_uncompressed_bytes=1000)

    with pytest.raises(PresentationRefused) as refused:
        package_facts(decks.text_deck(1), caps)

    assert refused.value.reason == "too_complex"


def test_a_package_with_too_many_entries_is_refused() -> None:
    caps = dataclasses.replace(CAPS, max_entries=5)

    with pytest.raises(PresentationRefused) as refused:
        package_facts(decks.text_deck(1), caps)

    assert refused.value.reason == "too_complex"


def test_the_slide_count_comes_from_the_slide_parts() -> None:
    assert package_facts(decks.text_deck(3), CAPS) == 3

    with pytest.raises(PresentationRefused) as refused:
        package_facts(decks.with_slide_count(decks.text_deck(1), CAPS.max_slides + 1), CAPS)

    assert (refused.value.reason, refused.value.count) == ("too_many_slides", CAPS.max_slides + 1)


def test_the_worker_checks_the_slide_cap_itself() -> None:
    """The worker reads a converted deck too (a .ppt), whose slides no earlier check counted."""
    caps = dataclasses.replace(CAPS, max_slides=4)

    with pytest.raises(PresentationRefused) as refused:
        presentation_to_blocks(decks.text_deck(5), caps)

    assert (refused.value.reason, refused.value.count) == ("too_many_slides", 5)


def test_a_zip_entry_marked_encrypted_is_refused_as_password_protected() -> None:
    with pytest.raises(PresentationRefused) as refused:
        package_facts(decks.with_encrypted_entry(decks.text_deck(1)), CAPS)

    assert refused.value.reason == "encrypted"


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"PK\x03\x04 not really a zip", "not_presentation"),
        (b"plain text", "not_presentation"),
    ],
)
def test_bytes_that_are_not_a_package_are_refused(content: bytes, reason: str) -> None:
    with pytest.raises(PresentationRefused) as refused:
        presentation_to_blocks(content, CAPS)

    assert refused.value.reason == reason


def test_a_word_document_is_not_a_presentation() -> None:
    from tests.unit.modules.parsers.real_files.samples import make_docx

    with pytest.raises(PresentationRefused) as refused:
        presentation_to_blocks(make_docx("Heading", ["text"]), CAPS)

    assert refused.value.reason == "not_presentation"


def test_a_deck_missing_its_slide_part_is_refused_as_malformed() -> None:
    deck = decks.text_deck(1)
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(deck)) as source, zipfile.ZipFile(out, "w") as target:
        for info in source.infolist():
            if info.filename != "ppt/slides/slide1.xml":
                target.writestr(info, source.read(info))

    with pytest.raises(PresentationRefused) as refused:
        presentation_to_blocks(out.getvalue(), CAPS)

    assert refused.value.reason == "malformed"


def test_a_refusal_survives_the_trip_from_a_worker() -> None:
    import pickle

    refused = pickle.loads(pickle.dumps(PresentationRefused("too_many_slides", 201)))

    assert (refused.reason, refused.count) == ("too_many_slides", 201)


def test_reading_a_deck_loads_neither_docling_nor_torch() -> None:
    import subprocess
    import sys

    script = (
        "import sys\n"
        "from app.modules.parsers.pptx.chat_presentation import presentation_to_blocks\n"
        "from app.services.chat_attachments.presentations import CAPS\n"
        "from tests.support.presentation_decks import fidelity_deck\n"
        "presentation_to_blocks(fidelity_deck(), CAPS)\n"
        "print(sorted(m for m in ('docling', 'torch', 'transformers') if m in sys.modules))\n"
    )
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120, check=True)

    assert out.stdout.strip().splitlines()[-1] == "[]"


def test_a_cold_worker_imports_its_readers_before_the_memory_limit(tmp_path: Path) -> None:
    """Under the limit, a cold import counts against the deck, and a refused allocation while importing is an
    OSError (ENOMEM), not a MemoryError: the deck would fail as neither too large nor malformed."""
    import subprocess
    import sys

    deck = tmp_path / "deck.pptx"
    deck.write_bytes(decks.text_deck(2))
    script = (
        "import contextlib, sys\n"
        "from app.modules.parsers.pptx import chat_presentation\n"
        "from app.services.chat_attachments.presentations import CAPS\n"
        "readers = ('pptx', 'pptx.enum.shapes', 'lxml.etree', 'PIL.Image', 'app.models.blocks', 'app.utils.image_utils')\n"
        "cold = []\n"
        "@contextlib.contextmanager\n"
        "def recorded(limit_bytes):\n"
        "    cold.extend(m for m in readers if m not in sys.modules)\n"
        "    yield lambda: False\n"
        "chat_presentation._memory_limited = recorded\n"
        "chat_presentation.presentation_to_blocks(open(sys.argv[1], 'rb').read(), CAPS)\n"
        "print(sorted(cold))\n"
    )
    out = subprocess.run([sys.executable, "-c", script, str(deck)], capture_output=True, text=True, timeout=120, check=True)

    assert out.stdout.strip().splitlines()[-1] == "[]"


def test_an_allocation_the_kernel_refuses_mid_read_is_a_memory_error_not_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno

    import pptx

    deck = decks.text_deck(2)

    def refused(*_a: object, **_k: object) -> None:
        raise OSError(errno.ENOMEM, "Cannot allocate memory")

    monkeypatch.setattr(pptx, "Presentation", refused)

    with pytest.raises(MemoryError):
        presentation_to_blocks(deck, CAPS)


def test_an_error_with_the_worker_near_its_memory_limit_is_a_memory_error_not_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """libxml2 reports a refused allocation as a syntax error; a deck that fails at its limit is too large."""
    import contextlib

    import pptx
    from lxml import etree

    from app.modules.parsers.pptx import chat_presentation

    deck = decks.text_deck(2)

    @contextlib.contextmanager
    def at_the_limit(_limit_bytes: int) -> Iterator[Callable[[], bool]]:
        yield lambda: True

    def unreadable(*_a: object, **_k: object) -> None:
        raise etree.XMLSyntaxError("Memory allocation failed", None, 0, 0)

    monkeypatch.setattr(chat_presentation, "_memory_limited", at_the_limit)
    monkeypatch.setattr(pptx, "Presentation", unreadable)

    with pytest.raises(MemoryError):
        presentation_to_blocks(deck, CAPS)


def test_a_zip64_record_is_refused_before_zipfile_parses_the_directory_it_points_at() -> None:
    """zipfile prefers a ZIP64 end record to the classic one, whose size field the bound reads: a file could claim a
    tiny directory there and have the event loop parse a huge one."""
    import struct

    deck = bytearray(decks.text_deck(1))
    end = deck.rfind(b"PK\x05\x06")
    locator = b"PK\x06\x07" + struct.pack("<IQI", 0, 0, 1)
    hostile = bytes(deck[:end]) + locator + bytes(deck[end:])

    with pytest.raises(PresentationRefused) as refused:
        package_facts(hostile, CAPS)

    assert refused.value.reason == "too_complex"


def test_the_directory_bound_reads_where_the_directory_lies_not_the_size_it_claims() -> None:
    import struct

    from app.modules.parsers.pptx import chat_presentation

    deck = bytearray(decks.text_deck(1))
    end = deck.rfind(b"PK\x05\x06")
    real = struct.unpack_from("<I", deck, end + 12)[0]
    struct.pack_into("<I", deck, end + 12, 10)

    assert chat_presentation._directory_size(bytes(deck)) == real


def test_a_picture_outside_the_media_folder_is_checked_too() -> None:
    deck = decks.picture_deck([decks.png()])
    with zipfile.ZipFile(io.BytesIO(deck)) as archive:
        media = next(name for name in archive.namelist() if name.startswith("ppt/media/"))
    hostile = decks.rewrite_members(deck, {"ppt/elsewhere/huge.png": decks.declared_png(20_000, 20_000)})
    assert media

    with pytest.raises(PresentationRefused) as refused:
        presentation_to_blocks(hostile, CAPS)

    assert refused.value.reason == "too_heavy"


def _with_doctype_in_slide(deck: bytes, encode: Callable[[str], bytes], padding: str = "") -> bytes:
    with zipfile.ZipFile(io.BytesIO(deck)) as archive:
        xml = archive.read("ppt/slides/slide1.xml").decode("utf-8")
    declaration, rest = xml.split("?>", 1)
    bomb = '<!DOCTYPE p:sld [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
    return decks.rewrite_members(deck, {"ppt/slides/slide1.xml": encode(f"{declaration}?>{padding}{bomb}{rest}")})


@pytest.mark.parametrize(
    "rewritten",
    [
        lambda deck: _with_doctype_in_slide(deck, lambda xml: xml.encode("utf-8"), padding=" " * 70_000),
        lambda deck: _with_doctype_in_slide(
            deck, lambda xml: xml.replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16"),
        ),
        lambda deck: _with_doctype_in_slide(deck, lambda xml: xml.encode("utf-8"), padding="<!-- a comment -->" * 5_000),
    ],
    ids=["past-the-first-64-kib", "utf-16", "after-comments"],
)
def test_a_dtd_anywhere_before_the_root_element_is_refused(rewritten: Callable[[bytes], bytes]) -> None:
    with pytest.raises(PresentationRefused) as refused:
        presentation_to_blocks(rewritten(decks.text_deck(1)), CAPS)

    assert refused.value.reason == "malformed"


def test_a_part_in_utf_16_without_a_dtd_is_read() -> None:
    deck = decks.text_deck(1)
    with zipfile.ZipFile(io.BytesIO(deck)) as archive:
        xml = archive.read("ppt/slides/slide1.xml").decode("utf-8")
    utf16 = xml.replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16")

    container = presentation_to_blocks(decks.rewrite_members(deck, {"ppt/slides/slide1.xml": utf16}), CAPS)

    assert _texts(container)[0] == "Slide 1: Title 1"


def test_a_comment_that_mentions_a_doctype_is_not_a_dtd() -> None:
    deck = decks.text_deck(1)
    with zipfile.ZipFile(io.BytesIO(deck)) as archive:
        xml = archive.read("ppt/slides/slide1.xml").decode("utf-8")
    declaration, rest = xml.split("?>", 1)
    commented = f"{declaration}?><!-- no <!DOCTYPE here -->{rest}".encode()

    container = presentation_to_blocks(decks.rewrite_members(deck, {"ppt/slides/slide1.xml": commented}), CAPS)

    assert _texts(container)[0] == "Slide 1: Title 1"


def test_running_out_of_memory_while_checking_the_xml_parts_is_a_memory_error(monkeypatch: pytest.MonkeyPatch) -> None:
    deck = decks.text_deck(1)

    def refused(*_a: object, **_k: object) -> bytes:
        raise MemoryError

    monkeypatch.setattr(zipfile.ZipExtFile, "read", refused)

    with pytest.raises(MemoryError):
        presentation_to_blocks(deck, CAPS)


def _inflate_failing_with(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    import zlib

    class Failing:
        unconsumed_tail = b""
        eof = False

        def decompress(self, *_a: object) -> bytes:
            raise zlib.error(message)

    real = zipfile._get_decompressor  # type: ignore[attr-defined]
    monkeypatch.setattr(
        zipfile, "_get_decompressor", lambda kind: Failing() if kind == zipfile.ZIP_DEFLATED else real(kind),
    )


def test_an_inflate_the_memory_limit_refused_is_a_memory_error_not_malformed(monkeypatch: pytest.MonkeyPatch) -> None:
    """zlib reports a window it could not allocate (Z_MEM_ERROR) as ``zlib.error``, not ``MemoryError``."""
    deck = decks.text_deck(1)
    _inflate_failing_with(monkeypatch, "Error -4 while decompressing data")

    with pytest.raises(MemoryError):
        presentation_to_blocks(deck, CAPS)


def test_a_damaged_deflate_stream_is_still_malformed(monkeypatch: pytest.MonkeyPatch) -> None:
    deck = decks.text_deck(1)
    _inflate_failing_with(monkeypatch, "Error -3 while decompressing data: invalid block type")

    with pytest.raises(PresentationRefused) as refused:
        presentation_to_blocks(deck, CAPS)
    assert refused.value.reason == "malformed"


def test_running_out_of_memory_while_checking_the_pictures_is_a_memory_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    deck = decks.text_deck(1)  # its thumbnail is the only part the picture check opens; the slides have none

    def refused(*_a: object, **_k: object) -> None:
        raise MemoryError

    monkeypatch.setattr(Image, "open", refused)

    with pytest.raises(MemoryError):
        presentation_to_blocks(deck, CAPS)


def test_a_paragraph_keeps_its_line_breaks_and_fields() -> None:
    from lxml import etree
    from pptx import Presentation

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Directions"
    frame = slide.placeholders[1].text_frame
    first = frame.paragraphs[0]
    first.add_run().text = "North"
    first.add_line_break()
    first.add_run().text = "South"
    second = frame.add_paragraph()
    second.add_run().text = "Page "
    field = etree.SubElement(second._p, "{http://schemas.openxmlformats.org/drawingml/2006/main}fld")
    field.set("id", "{B6F15528-21DE-4FAA-801E-634DDDAF4B2B}")
    field.set("type", "slidenum")
    etree.SubElement(field, "{http://schemas.openxmlformats.org/drawingml/2006/main}t").text = "7"
    out = io.BytesIO()
    deck.save(out)

    texts = _texts(presentation_to_blocks(out.getvalue(), CAPS))

    assert "North\nSouth" in texts
    assert "Page 7" in texts


def test_an_xy_chart_keeps_each_point() -> None:
    from pptx import Presentation
    from pptx.chart.data import XyChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Readings"
    data = XyChartData()
    series = data.add_series("Measurements")
    series.add_data_point(1, 10)
    series.add_data_point(2.5, 20)
    slide.shapes.add_chart(XL_CHART_TYPE.XY_SCATTER, Inches(1), Inches(1), Inches(6), Inches(4), data)
    out = io.BytesIO()
    deck.save(out)

    texts = _texts(presentation_to_blocks(out.getvalue(), CAPS))

    assert "Series: Measurements, X: 1, Y: 10" in texts
    assert "Series: Measurements, X: 2.5, Y: 20" in texts


def test_a_bubble_chart_keeps_each_point_and_its_size() -> None:
    from pptx import Presentation
    from pptx.chart.data import BubbleChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Markets"
    data = BubbleChartData()
    data.add_series("Regions").add_data_point(3, 4, 12)
    slide.shapes.add_chart(XL_CHART_TYPE.BUBBLE, Inches(1), Inches(1), Inches(6), Inches(4), data)
    out = io.BytesIO()
    deck.save(out)

    texts = _texts(presentation_to_blocks(out.getvalue(), CAPS))

    assert "Series: Regions, X: 3, Y: 4, Size: 12" in texts


def test_a_zip_of_a_version_python_cannot_read_is_refused_before_it_is_stored() -> None:
    deck = bytearray(decks.text_deck(1))
    at = deck.find(b"PK\x01\x02")
    while at >= 0:
        deck[at + 6] = 99  # "version needed to extract" 9.9, past zipfile's 6.3
        at = deck.find(b"PK\x01\x02", at + 4)

    with pytest.raises(PresentationRefused) as refused:
        package_facts(bytes(deck), CAPS)

    assert refused.value.reason == "malformed"


def test_a_zip_comment_that_holds_the_zip64_signature_is_not_zip64() -> None:
    out = io.BytesIO(decks.text_deck(2))
    with zipfile.ZipFile(out, "a") as archive:
        archive.comment = b"exported PK\x06\x07 PK\x06\x06 by a tool"

    assert package_facts(out.getvalue(), CAPS) == 2


def _with_slide_renamed(deck: bytes, new_name: str, slide_xml: Callable[[bytes], bytes] = lambda xml: xml) -> bytes:
    """The first slide stored as *new_name*, with the relationships and the content-type override that point at it."""
    old_name = "ppt/slides/slide1.xml"
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(deck)) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            data = source.read(info.filename)
            name = info.filename
            if name == old_name:
                name, data = new_name, slide_xml(data)
            elif name == "ppt/slides/_rels/slide1.xml.rels":
                name = f"ppt/slides/_rels/{new_name.rsplit('/', 1)[1]}.rels"
            elif name.endswith((".rels", "[Content_Types].xml")):
                data = data.replace(b"slides/slide1.xml", new_name.removeprefix("ppt/").encode())
            target.writestr(name, data)
    return out.getvalue()


def test_a_dtd_in_a_part_whose_content_type_is_xml_is_refused_whatever_its_name() -> None:
    def with_doctype(xml: bytes) -> bytes:
        declaration, rest = xml.split(b"?>", 1)
        return declaration + b'?><!DOCTYPE p:sld [<!ENTITY a "aaaaaaaa">]>' + rest

    deck = _with_slide_renamed(decks.text_deck(1), "ppt/slides/slide1.dat", with_doctype)

    with pytest.raises(PresentationRefused) as refused:
        presentation_to_blocks(deck, CAPS)

    assert refused.value.reason == "malformed"


def test_a_slide_stored_under_another_name_is_still_read() -> None:
    deck = _with_slide_renamed(decks.text_deck(1), "ppt/slides/slide1.dat")

    assert _texts(presentation_to_blocks(deck, CAPS))[0] == "Slide 1: Title 1"


def test_running_out_of_memory_while_converting_a_picture_is_a_memory_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    from app.modules.parsers.pptx import chat_presentation

    def refused(*_a: object, **_k: object) -> None:
        raise MemoryError

    monkeypatch.setattr(Image, "open", refused)

    with pytest.raises(MemoryError):
        chat_presentation._as_png(decks.png())


def test_a_chart_s_values_are_read_from_its_cache_in_one_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """python-pptx looks each value up with its own search of the cache: quadratic in the points."""
    from pptx.oxml.chart.series import CT_NumDataSource

    deck = decks.fidelity_deck()

    def per_point(*_a: object, **_k: object) -> None:
        raise AssertionError("a value was looked up point by point")

    monkeypatch.setattr(CT_NumDataSource, "pt_v", per_point)

    texts = _texts(presentation_to_blocks(deck, CAPS))

    assert "Category: CAT-East, SERIES-Sales: 1.5, SERIES-Costs: 0.5" in texts


def test_a_category_chart_without_category_labels_keeps_its_values() -> None:
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Unlabelled"
    data = CategoryChartData()
    data.categories = ["a", "b"]
    data.add_series("Sales", (10, 20))
    frame = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1), Inches(6), Inches(4), data)
    for series in frame.chart._chartSpace.xpath(".//c:ser"):
        for categories in series.xpath("./c:cat"):
            series.remove(categories)
    out = io.BytesIO()
    deck.save(out)

    texts = _texts(presentation_to_blocks(out.getvalue(), CAPS))

    assert "Point: 1, Sales: 10" in texts
    assert "Point: 2, Sales: 20" in texts


@pytest.mark.parametrize("attribute", ["plots", "has_title"])
def test_running_out_of_memory_while_reading_a_chart_is_a_memory_error(
    attribute: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A placeholder would report the upload a success and keep the worker that ran out."""
    from pptx.chart.chart import Chart

    deck = decks.fidelity_deck()

    def refused(_self: object) -> None:
        raise MemoryError

    monkeypatch.setattr(Chart, attribute, property(refused))

    with pytest.raises(MemoryError):
        presentation_to_blocks(deck, CAPS)


def test_running_out_of_memory_while_reading_a_diagram_is_a_memory_error() -> None:
    from types import SimpleNamespace

    from lxml import etree

    from app.modules.parsers.pptx import chat_presentation

    frame = etree.fromstring(
        f'<p:graphicFrame xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        f'xmlns:a="{chat_presentation._DRAWING_NS}" xmlns:dgm="{chat_presentation._DIAGRAM_URI}" '
        f'xmlns:r="{chat_presentation._REL_NS}"><a:graphic><a:graphicData uri="{chat_presentation._DIAGRAM_URI}">'
        '<dgm:relIds r:dm="rId2"/></a:graphicData></a:graphic></p:graphicFrame>'
    )

    def refused(_rel_id: str) -> None:
        raise MemoryError

    with pytest.raises(MemoryError):
        chat_presentation._smartart(
            chat_presentation._Builder(CAPS), SimpleNamespace(related_part=refused), SimpleNamespace(_element=frame), 1,
        )
