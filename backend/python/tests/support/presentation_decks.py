"""Real PowerPoint decks for the chat-attachment tests, built in memory with python-pptx (no binary fixtures).

``fidelity_deck`` holds what real decks are made of beyond titles and bullets: a native chart, SmartArt, nested
groups, a hidden slide and a slide with no title. Every piece of text in it carries a sentinel a test can look for.
The helpers at the bottom rewrite a deck's zip to make the hostile variants (a DTD, a lying size, a huge picture).
"""
from __future__ import annotations

import io
import struct
import zipfile
import zlib

NOTE_SENTINEL = "NOTE-SENTINEL"
CELL_SENTINEL = "CELL-R1C1"
CHART_SENTINELS = ("CHART-TITLE-Sales", "CAT-East", "CAT-West", "SERIES-Sales", "SERIES-Costs")
SMARTART_SENTINELS = ("SMART-STEP-1", "SMART-STEP-2")

_DGM = "http://schemas.openxmlformats.org/drawingml/2006/diagram"


def png(width: int = 64, height: int = 48, color: tuple[int, int, int] = (200, 30, 30)) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), color).save(out, "PNG")
    return out.getvalue()


def noisy_jpeg(seed: int, size: tuple[int, int] = (800, 600)) -> bytes:
    """A photo-like JPEG that does not compress away, so picture byte budgets are really spent."""
    import random

    from PIL import Image

    random.seed(seed)
    out = io.BytesIO()
    Image.effect_noise(size, 60).convert("RGB").save(out, "JPEG", quality=85)
    return out.getvalue()


def declared_png(width: int, height: int) -> bytes:
    """A tiny PNG whose header declares *width* x *height*: decoding it would take width*height*4 bytes."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\x00" * 16)) + chunk(b"IEND", b"")


def _add_smartart(presentation: object, slide: object, texts: tuple[str, ...]) -> None:
    from lxml import etree
    from pptx.opc.constants import RELATIONSHIP_TYPE
    from pptx.opc.package import Part
    from pptx.opc.packuri import PackURI

    points = "".join(
        f'<dgm:pt modelId="{{0000000{i}-0000-0000-0000-000000000000}}"><dgm:t><a:bodyPr/>'
        f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p></dgm:t></dgm:pt>"
        for i, text in enumerate(texts)
    )
    data = (
        f'<dgm:dataModel xmlns:dgm="{_DGM}" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        f"<dgm:ptLst>{points}</dgm:ptLst></dgm:dataModel>"
    ).encode()
    part = Part(
        PackURI("/ppt/diagrams/data1.xml"),
        "application/vnd.openxmlformats-officedocument.drawingml.diagramData+xml",
        presentation.part.package,  # type: ignore[attr-defined]
        data,
    )
    rel = slide.part.relate_to(part, RELATIONSHIP_TYPE.DIAGRAM_DATA)  # type: ignore[attr-defined]
    frame = (
        '<p:graphicFrame xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<p:nvGraphicFramePr><p:cNvPr id="99" name="Diagram 1"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>'
        '<p:xfrm><a:off x="0" y="0"/><a:ext cx="3000000" cy="2000000"/></p:xfrm>'
        f'<a:graphic><a:graphicData uri="{_DGM}"><dgm:relIds xmlns:dgm="{_DGM}" '
        f'r:dm="{rel}" r:lo="{rel}" r:qs="{rel}" r:cs="{rel}"/></a:graphicData></a:graphic></p:graphicFrame>'
    )
    slide.shapes._spTree.append(etree.fromstring(frame))  # type: ignore[attr-defined]


def fidelity_deck() -> bytes:
    """Seven slides: bullets and notes, a table and a picture, a chart, nested groups, SmartArt, a hidden slide, and
    a slide with no title."""
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Quarterly review TITLE-ONE"
    body = slide.placeholders[1].text_frame
    body.text = "Revenue grew BULLET-A"
    nested = body.add_paragraph()
    nested.text = "Costs fell BULLET-B"
    nested.level = 1
    slide.notes_slide.notes_text_frame.text = f"Mention the {NOTE_SENTINEL} to the board"

    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Numbers TITLE-TWO"
    table = slide.shapes.add_table(2, 2, Inches(1), Inches(1.5), Inches(4), Inches(1)).table
    for r in range(2):
        for c in range(2):
            table.cell(r, c).text = f"CELL-R{r}C{c}"
    slide.shapes.add_picture(io.BytesIO(png()), Inches(6), Inches(2))

    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Chart TITLE-THREE"
    data = CategoryChartData()
    data.categories = ["CAT-East", "CAT-West"]
    data.add_series("SERIES-Sales", (1.5, 2.5))
    data.add_series("SERIES-Costs", (0.5, 0.7))
    chart = slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1.5), Inches(6), Inches(4), data,
    ).chart
    chart.has_title = True
    chart.chart_title.text_frame.text = "CHART-TITLE-Sales"

    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Group TITLE-FOUR"
    group = slide.shapes.add_group_shape()
    group.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1)).text_frame.text = "GROUPED-TEXT-1"
    inner = group.shapes.add_group_shape()
    inner.shapes.add_textbox(Inches(1), Inches(3), Inches(3), Inches(1)).text_frame.text = "NESTED-GROUP-TEXT"

    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "SmartArt TITLE-FIVE"
    _add_smartart(deck, slide, SMARTART_SENTINELS)

    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Hidden TITLE-SIX"
    slide.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1)).text_frame.text = "HIDDEN-SLIDE-TEXT"
    slide._element.set("show", "0")

    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1)).text_frame.text = "UNTITLED-SLIDE-TEXT"
    return _save(deck)


def text_deck(slides: int, *, notes: bool = True) -> bytes:
    """*slides* slides, each with a title "Slide k title", one bullet and (with *notes*) a note."""
    from pptx import Presentation

    deck = Presentation()
    for k in range(1, slides + 1):
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = f"Title {k}"
        slide.placeholders[1].text_frame.text = f"Bullet {k}"
        if notes:
            slide.notes_slide.notes_text_frame.text = f"Note {k}"
    return _save(deck)


def picture_deck(pictures: list[bytes]) -> bytes:
    """One slide per picture."""
    from pptx import Presentation
    from pptx.util import Inches

    deck = Presentation()
    for k, picture in enumerate(pictures, start=1):
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = f"Picture slide {k}"
        slide.shapes.add_picture(io.BytesIO(picture), Inches(1), Inches(2))
    return _save(deck)


def _save(deck: object) -> bytes:
    out = io.BytesIO()
    deck.save(out)  # type: ignore[attr-defined]
    return out.getvalue()


def rewrite_members(content: bytes, replace: dict[str, bytes]) -> bytes:
    """*content* with the named members' bytes replaced (or added)."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(content)) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            target.writestr(info.filename, replace.pop(info.filename, None) or source.read(info.filename))
        for name, data in replace.items():
            target.writestr(name, data)
    return out.getvalue()


def billion_laughs_slide(content: bytes) -> bytes:
    """The deck with its first slide's XML replaced by an entity-expansion bomb."""
    entities = '<!ENTITY a0 "lol">' + "".join(f'<!ENTITY a{i} "{f"&a{i - 1};" * 10}">' for i in range(1, 10))
    bomb = (
        f'<?xml version="1.0"?><!DOCTYPE p:sld [{entities}]>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">&a9;</p:sld>'
    ).encode()
    return rewrite_members(content, {"ppt/slides/slide1.xml": bomb})


def lying_size_member(content: bytes, name: str, actual: bytes) -> bytes:
    """The deck with member *name* holding *actual*, while both zip headers declare it 16 bytes long."""
    rewritten = rewrite_members(content, {name: actual})
    data = bytearray(rewritten)
    encoded = name.encode()
    for signature, size_offset in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):
        at = data.find(signature)
        while at >= 0:
            name_offset = 30 if signature == b"PK\x03\x04" else 46
            name_length = struct.unpack_from("<H", data, at + (26 if signature == b"PK\x03\x04" else 28))[0]
            if bytes(data[at + name_offset:at + name_offset + name_length]) == encoded:
                struct.pack_into("<I", data, at + size_offset, 16)
            at = data.find(signature, at + 4)
    return bytes(data)


def with_slide_count(content: bytes, count: int) -> bytes:
    """A deck whose package holds *count* slide parts, made by copying its first slide part (python-pptx would
    take minutes to build hundreds of real slides)."""
    with zipfile.ZipFile(io.BytesIO(content)) as source:
        slide = source.read("ppt/slides/slide1.xml")
    return rewrite_members(content, {f"ppt/slides/slide{k}.xml": slide for k in range(2, count + 1)})


ENCRYPTED_ENTRY_FLAG = 0x1


def with_encrypted_entry(content: bytes) -> bytes:
    """The deck with the zip-level "encrypted" flag set on its first entry (central directory and local header)."""
    data = bytearray(content)
    for signature, flag_offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        at = data.find(signature)
        struct.pack_into("<H", data, at + flag_offset, struct.unpack_from("<H", data, at + flag_offset)[0] | 1)
    return bytes(data)


OLE2_MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")


def ole2(*streams: str) -> bytes:
    """A minimal OLE2 compound file whose directory lists *streams* (at most three, each empty)."""
    assert len(streams) <= 3
    free, end, fat_sector = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD
    header = bytearray(512)
    header[:8] = OLE2_MAGIC
    struct.pack_into("<HHHHH", header, 24, 0x3E, 3, 0xFFFE, 9, 6)
    struct.pack_into("<IIIIIIIII", header, 44, 1, 1, 0, 4096, end, 0, end, 0, 0)
    struct.pack_into("<108I", header, 80, *([free] * 108))
    fat = struct.pack("<128I", fat_sector, end, *([free] * 126))

    def entry(name: str, kind: int) -> bytes:
        raw = bytearray(128)
        encoded = (name + "\0").encode("utf-16-le")
        raw[:len(encoded)] = encoded
        struct.pack_into("<HBB", raw, 64, len(encoded), kind, 1)
        struct.pack_into("<III", raw, 68, free, free, free)
        struct.pack_into("<II", raw, 116, end, 0)
        return bytes(raw)

    directory = entry("Root Entry", 5) + b"".join(entry(name, 2) for name in streams)
    directory += bytes(512 - len(directory))
    return bytes(header) + fat + directory
