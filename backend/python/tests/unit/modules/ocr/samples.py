"""PDFs for the OCR tests, generated so the expected text is known exactly: scans, text layers that are not text,
text drawn as outlines, and inputs that must hit a cap."""

from __future__ import annotations

import io
import random
import zlib

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

A4 = (595.0, 842.0)

SCAN_LINES = [
    "CALIBRATION CERTIFICATE 204417",
    "Instrument: pressure gauge model K5A",
    "Calibrated on 14 October 2026 by Verrell Bay Instruments",
    "Reference standard traceable to the national laboratory",
    "Reading at 10 bar: 10.02 bar, within tolerance",
    "Next calibration due before 14 October 2027",
]


def scan_image(lines: list[str], dpi: int = 200, skew_deg: float = 0.0, noise: int = 0, seed: int = 7) -> Image.Image:
    """A page image of ``lines`` in black on white, as a scanner would give it."""
    width, height = int(A4[0] / 72 * dpi), int(A4[1] / 72 * dpi)
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=int(dpi * 0.16))
    y = int(dpi * 0.8)
    for line in lines:
        draw.text((int(dpi * 0.8), y), line, fill=0, font=font)
        y += int(dpi * 0.32)
    if skew_deg:
        image = image.rotate(skew_deg, fillcolor=255, resample=Image.Resampling.BICUBIC)
    if noise:
        rnd = random.Random(seed)
        pixels = image.load()
        for _ in range(noise):
            pixels[rnd.randrange(width), rnd.randrange(height)] = 0
    return image


def _jpeg(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=85)
    return out.getvalue()


def scan_pdf(pages: list[list[str]] | None = None, dpi: int = 200, **kw: object) -> bytes:
    """One full-page JPEG per page, no text layer."""
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=A4)
    for lines in pages or [SCAN_LINES]:
        pdf.drawImage(ImageReader(io.BytesIO(_jpeg(scan_image(lines, dpi, **kw)))), 0, 0, *A4)  # type: ignore[arg-type]
        pdf.showPage()
    pdf.save()
    return buf.getvalue()


def text_pdf_with(lines: list[str], font: str = "Helvetica", invisible: bool = False, over_scan: bool = False) -> bytes:
    """A page whose text layer holds ``lines``; drawn invisibly (render mode 3) over a scan when asked."""
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=A4)
    if font == "HeiseiMin-W3":
        pdfmetrics.registerFont(UnicodeCIDFont(font))
    if over_scan:
        pdf.drawImage(ImageReader(io.BytesIO(_jpeg(scan_image(SCAN_LINES)))), 0, 0, *A4)
    text = pdf.beginText(50, 780)
    text.setFont(font, 11)
    if invisible:
        text.setTextRenderMode(3)
    for line in lines:
        text.textLine(line)
    pdf.drawText(text)
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


def mixed_pdf() -> bytes:
    """Page 1 text, page 2 a scan, page 3 blank, page 4 text drawn as outlines with only a page number as text."""
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=A4)
    text = pdf.beginText(50, 780)
    text.setFont("Helvetica", 11)
    for _ in range(30):
        text.textLine("The quick brown fox jumps over the lazy dog, twice in every line of this page.")
    pdf.drawText(text)
    pdf.showPage()
    pdf.drawImage(ImageReader(io.BytesIO(_jpeg(scan_image(SCAN_LINES)))), 0, 0, *A4)
    pdf.showPage()
    pdf.showPage()
    for row in range(30):
        for col in range(12):
            path = pdf.beginPath()
            x, y = 40 + col * 42, 780 - row * 24
            path.moveTo(x, y)
            path.curveTo(x + 8, y + 12, x + 20, y - 6, x + 30, y + 4)
            pdf.drawPath(path)
    pdf.setFont("Helvetica", 9)
    pdf.drawString(290, 20, "4")
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


def low_density_text_pdf() -> bytes:
    """Two pages of real text, the second short and sparse (about 95 characters, no pictures): a page today's
    density rule calls scanned."""
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=A4)
    text = pdf.beginText(50, 780)
    text.setFont("Helvetica", 11)
    for _ in range(40):
        text.textLine("Kelpie K5 product specification: operating range, tolerances and the service interval.")
    pdf.drawText(text)
    pdf.showPage()
    pdf.setFont("Helvetica", 9)
    pdf.drawString(50, 780, "Revision history: issued 2026-09-01, reviewed 2026-10-15, approved by engineering.")
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


def image_bomb_pdf(width: int = 50_000, height: int = 50_000, pages: int = 1) -> bytes:
    """Pages each holding one 1-bit image whose dictionary claims ``width`` x ``height`` pixels from a few KB of
    Flate data: decoded, it would take gigabytes."""
    row = b"\x00" + b"\xff" * ((width + 7) // 8)
    data = zlib.compress(row * 64, 9)
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{3 + i * 3} 0 R" for i in range(pages))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode())
    for i in range(pages):
        _page, content, image = 3 + i * 3, 4 + i * 3, 5 + i * 3
        draw = b"q 595 0 0 842 0 0 cm /Im0 Do Q"
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {content} 0 R "
            f"/Resources << /XObject << /Im0 {image} 0 R >> >> >>".encode()
        )
        objects.append(f"<< /Length {len(draw)} >>\nstream\n".encode() + draw + b"\nendstream")
        objects.append(
            f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} /ColorSpace /DeviceGray "
            f"/BitsPerComponent 1 /Filter /FlateDecode /Length {len(data)} >>\nstream\n".encode()
            + data + b"\nendstream"
        )
    out = io.BytesIO()
    out.write(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def _pdf(objects: list[bytes]) -> bytes:
    out = io.BytesIO()
    out.write(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def _gray_image(width: int, height: int) -> bytes:
    """An 8-bit gray image object of ``width`` x ``height`` zeros: a few KB of Flate, ``width * height`` bytes decoded."""
    compressor = zlib.compressobj(9)
    row = b"\x00" * width
    data = b"".join(compressor.compress(row) for _ in range(height)) + compressor.flush()
    return (
        f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} /ColorSpace /DeviceGray "
        f"/BitsPerComponent 8 /Filter /FlateDecode /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"
    )


def _stream(data: bytes, entries: str = "") -> bytes:
    return f"<< {entries} /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"


def many_images_pdf(count: int, width: int, height: int) -> bytes:
    """One page drawing ``count`` separate images of ``width`` x ``height`` pixels, each under a per-image cap that
    their sum is over."""
    image = _gray_image(width, height)
    names = " ".join(f"/Im{i} {5 + i} 0 R" for i in range(count))
    draw = b"".join(f"q 612 0 0 792 0 0 cm /Im{i} Do Q ".encode() for i in range(count))
    return _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /XObject << {names} >> >> "
        f"/Contents 4 0 R >>".encode(),
        _stream(draw),
        *([image] * count),
    ])


def nested_image_pdf(depth: int, width: int = 100, height: int = 100) -> bytes:
    """One page whose only content is an image inside ``depth`` nested form XObjects (0: drawn by the page)."""
    first = "/Im0 5 0 R" if depth == 0 else "/Fm0 6 0 R"
    name = b"/Im0" if depth == 0 else b"/Fm0"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /XObject << {first} >> >> "
        f"/Contents 4 0 R >>".encode(),
        _stream(b"q 612 0 0 792 0 0 cm " + name + b" Do Q"),
        _gray_image(width, height),
    ]
    for level in range(depth):
        last = level == depth - 1
        child = "/Im0 5 0 R" if last else f"/Fm0 {7 + level} 0 R"
        objects.append(_stream(b"/Im0 Do" if last else b"/Fm0 Do",
                               f"/Type /XObject /Subtype /Form /BBox [0 0 1 1] /Resources << /XObject << {child} >> >>"))
    return _pdf(objects)


def cyclic_form_pdf() -> bytes:
    """One page drawing a form XObject that draws itself."""
    return _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /XObject << /Fm0 5 0 R >> >> "
        b"/Contents 4 0 R >>",
        _stream(b"q 612 0 0 792 0 0 cm /Fm0 Do Q"),
        _stream(b"/Fm0 Do", "/Type /XObject /Subtype /Form /BBox [0 0 1 1] /Resources << /XObject << /Fm0 5 0 R >> >>"),
    ])


def annotation_images_pdf(count: int, width: int, height: int, *, nested: bool = False) -> bytes:
    """One page with a small scanned image of its own and a stamp annotation whose appearance draws ``count`` images
    of ``width`` x ``height`` pixels (inside one more form when ``nested``). The page renders with them."""
    names = " ".join(f"/Im{i} {7 + i} 0 R" for i in range(count))
    draw = b"".join(f"q 612 0 0 792 0 0 cm /Im{i} Do Q ".encode() for i in range(count))
    appearance = f"/Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /XObject << {names} >> >>"
    if nested:
        inner = 7 + count + 1
        appearance_obj = _stream(b"/Fm0 Do", f"/Type /XObject /Subtype /Form /BBox [0 0 612 792] "
                                            f"/Resources << /XObject << /Fm0 {inner} 0 R >> >>")
    else:
        appearance_obj = _stream(draw, appearance)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Annots [6 0 R] "
        f"/Resources << /XObject << /S0 {7 + count} 0 R >> >> /Contents 4 0 R >>".encode(),
        _stream(b"q 612 0 0 792 0 0 cm /S0 Do Q"),
        appearance_obj,
        b"<< /Type /Annot /Subtype /Stamp /Rect [0 0 612 792] /F 4 /AP << /N 5 0 R >> >>",
        *([_gray_image(width, height)] * count),
        _gray_image(1000, 1000),
    ]
    if nested:
        objects.append(_stream(draw, appearance))
    return _pdf(objects)


def font_file(name: str = "DejaVuSans.ttf") -> str | None:
    """A system font with Latin, Greek and Cyrillic glyphs (Pillow's own default font has Latin only)."""
    import glob

    found = sorted(glob.glob(f"/usr/share/fonts/**/{name}", recursive=True))
    return found[0] if found else None


def degraded_scan_pdf(
    lines: list[str] | list[tuple[float, list[str]]], font: str, *, dpi: int = 200, pt: float = 11.0,
    degrade: dict[str, float] | None = None, seed: int = 0,
) -> bytes:
    """One page in ``font``, optionally degraded as a poor scanner would: rotated, blurred, speckled and saved as a
    low-quality JPEG (``degrade``: rot, blur, noise share of pixels, JPEG q). ``lines`` is one column of lines, or
    columns as ``(left edge in inches, lines)``."""
    from PIL import ImageFilter

    columns = lines if lines and isinstance(lines[0], tuple) else [(0.8, lines)]
    rnd = random.Random(seed)
    width, height = int(8.27 * dpi), int(11.69 * dpi)
    background = 232 if degrade else 255
    image = Image.new("L", (width, height), background)
    draw = ImageDraw.Draw(image)
    face = ImageFont.truetype(font, int(pt / 72 * dpi))
    for left, column in columns:  # type: ignore[misc]
        y = dpi
        for line in column:
            draw.text((int(dpi * left), y), line, fill=20 if degrade else 0, font=face)
            y += int(pt / 72 * dpi * 1.8)
    quality = 75
    if degrade:
        image = image.rotate(degrade.get("rot", 0.0), fillcolor=background, expand=False)
        image = image.filter(ImageFilter.GaussianBlur(degrade.get("blur", 0.0)))
        pixels = image.load()
        for _ in range(int(width * height * degrade.get("noise", 0.0))):
            pixels[rnd.randrange(width), rnd.randrange(height)] = rnd.choice((0, 255))
        quality = int(degrade.get("q", 40))
    jpeg = io.BytesIO()
    image.convert("RGB").save(jpeg, "JPEG", quality=quality)
    out = io.BytesIO()
    Image.open(io.BytesIO(jpeg.getvalue())).save(out, "PDF", resolution=dpi)
    return out.getvalue()


def _small_image(extra: str = "") -> bytes:
    data = zlib.compress(b"\x40" * 10_000)
    return (
        f"<< /Type /XObject /Subtype /Image /Width 100 /Height 100 /ColorSpace /DeviceGray /BitsPerComponent 8 "
        f"/Filter /FlateDecode {extra} /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"
    )


def _coded_image(filter_name: str, header: bytes, *, array: bool = False) -> bytes:
    """A 100 x 100 image by its dictionary whose JPEG or JPEG 2000 header says otherwise (only the header is there).
    ``array``: ``filter_name`` is a chain of filters."""
    filters = f"[/{filter_name}]" if array else f"/{filter_name}"
    return (
        f"<< /Type /XObject /Subtype /Image /Width 100 /Height 100 /ColorSpace /DeviceGray /BitsPerComponent 8 "
        f"/Filter {filters} /Length {len(header)} >>\nstream\n".encode() + header + b"\nendstream"
    )


def _flate_stream(fill: bytes, count: int, tail: bytes, entries: str = "") -> bytes:
    """A Flate stream of ``count`` bytes of ``fill`` then ``tail``, compressed in pieces (``count`` can be GBs)."""
    compressor, piece, parts = zlib.compressobj(6), fill * (16 << 20), []
    while count > 0:
        parts.append(compressor.compress(piece[:min(count, len(piece))]))
        count -= len(piece)
    data = b"".join(parts) + compressor.compress(tail) + compressor.flush()
    return f"<< {entries} /Filter /FlateDecode /Length {len(data)} >>\nstream\n".encode() + data + b"\nendstream"


def _jpeg_header(width: int, height: int, *, progressive: bool = False) -> bytes:
    marker = b"\xff\xc2" if progressive else b"\xff\xc0"
    sof = marker + b"\x00\x0b\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x01\x01\x11\x00"
    return b"\xff\xd8" + b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + sof + b"\xff\xd9"


def _jpx_header(width: int, height: int) -> bytes:
    siz = (b"\xff\x51\x00\x29\x00\x00" + width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes(8)
           + width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes(8) + b"\x00\x01\x07\x01\x01")
    return b"\xff\x4f" + siz + b"\xff\xd9"


def hidden_image_pdf(kind: str, side: int, *, real: bool = False) -> bytes:
    """One page whose decoded pixels hide from its page objects' sizes: a ``side`` x ``side`` gray image used as a
    soft mask (``smask``), a stencil mask (``mask``), a tiling-pattern cell (``pattern``), a Type 3 glyph (``type3``),
    a soft mask inside a form (``form_smask``), an annotation's appearance (``annot_smask``), an appearance that is a
    dictionary of states (``annot_states``), a pattern cell (``pattern_smask``) or a Type 3 glyph (``type3_smask``); or
    a soft mask drawn once by the page and again by a form (``smask_twice``); or
    a 100 x 100 image whose JPEG (``jpeg``, ``jpeg_progressive``) or JPEG 2000 (``jpx``) header says ``side`` x ``side``, or whose soft mask
    is such a JPEG 2000 (``smask_jpx``), or a JP2 file whose codestream says so behind a 100 KB box (``jp2_box_far``)
    or behind a box holding a false 10 x 10 codestream start (``jp2_fake_siz``), behind a filter chain
    (``jpx_filter_chain``, and as a soft mask ``smask_jpx_chain``), or as a stencil mask (``mask_jpx``); a soft-masked
    image in an ExtGState soft-mask group (``extg_smask_group``). Decoded when the page loads, not when it renders:
    a content stream of ``side``^2 bytes (``content_bomb``), an inline image of ``side``^2 (``inline_huge``), an ICC
    profile of ``side``^2 bytes (``icc_bomb``). ``colour_key``: a /Mask array, which is no
    image. ``kids_junk_first`` and ``kids_dup_innocent`` put the ``smask`` page behind a page-tree entry that is no
    page, or behind one image-free page listed twice: pdfium and pikepdf then number the pages differently.

    By default only the dictionaries are real and the image data is a token, for checks that never decode; ``real``
    writes data the renderer decodes in full."""
    data = zlib.compress(b"\x80" * 64)
    big = (_gray_image(side, side) if real else
           (f"<< /Type /XObject /Subtype /Image /Width {side} /Height {side} /ColorSpace /DeviceGray /BitsPerComponent 8 "
            f"/Filter /FlateDecode /Length {len(data)} >>\nstream\n").encode() + data + b"\nendstream")
    head = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>"]
    draw = b"q 612 0 0 792 0 0 cm /Im1 Do Q"
    page = "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources {res} {extra} /Contents 4 0 R >>"
    if kind in ("smask", "mask"):
        key = "/SMask" if kind == "smask" else "/Mask"
        stencil = big if kind == "smask" else big.replace(
            b"/ColorSpace /DeviceGray /BitsPerComponent 8", b"/ImageMask true /BitsPerComponent 1")
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _small_image(f"{key} 6 0 R"), stencil]
    elif kind == "colour_key":
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _small_image("/Mask [0 10]")]
    elif kind == "form_smask":
        objects = [page.format(res="<< /XObject << /Fm1 5 0 R >> >>", extra="").encode(),
                   _stream(b"q /Fm1 Do Q"),
                   _stream(draw, "/Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /XObject << /Im1 6 0 R >> >>"),
                   _small_image("/SMask 7 0 R"), big]
    elif kind == "annot_smask":
        objects = [page.format(res="<< >>", extra="/Annots [5 0 R]").encode(), _stream(b""),
                   b"<< /Type /Annot /Subtype /Stamp /Rect [0 0 612 792] /F 4 /AP << /N 6 0 R >> >>",
                   _stream(draw, "/Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /XObject << /Im1 7 0 R >> >>"),
                   _small_image("/SMask 8 0 R"), big]
    elif kind == "pattern":
        objects = [page.format(res="<< /Pattern << /P1 5 0 R >> >>", extra="").encode(),
                   _stream(b"/Pattern cs /P1 scn 0 0 612 792 re f"),
                   _stream(draw, "/Type /Pattern /PatternType 1 /PaintType 1 /TilingType 1 /BBox [0 0 612 792] "
                                 "/XStep 612 /YStep 792 /Resources << /XObject << /Im1 6 0 R >> >>"), big]
    elif kind == "type3":
        objects = [page.format(res="<< /Font << /F1 5 0 R >> >>", extra="").encode(),
                   _stream(b"BT /F1 600 Tf 0 100 Td (a) Tj ET"),
                   b"<< /Type /Font /Subtype /Type3 /FontBBox [0 0 1000 1000] /FontMatrix [0.001 0 0 0.001 0 0] "
                   b"/CharProcs << /a 6 0 R >> /Encoding << /Type /Encoding /Differences [97 /a] >> /FirstChar 97 "
                   b"/LastChar 97 /Widths [1000] /Resources << /XObject << /Im1 7 0 R >> >> >>",
                   _stream(b"1000 0 d0 q 1000 0 0 1000 0 0 cm /Im1 Do Q"), big]
    elif kind in ("jpeg", "jpx", "jpeg_progressive"):
        header = (_jpx_data(side, real=real) if kind == "jpx" else
                  _jpeg_header(side, side, progressive=kind == "jpeg_progressive"))
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _coded_image("JPXDecode" if kind == "jpx" else "DCTDecode", header)]
    elif kind == "dct_progressive":
        # A legal page: an A4 RGB scan of side x side*1.414 stored as a progressive JPEG (4:4:4), as web and print
        # exports write them.
        height = round(side * 1.4142)
        scan = scan_image(SCAN_LINES, dpi=round(side / 8.27)).convert("RGB").resize((side, height))
        out = io.BytesIO()
        scan.save(out, "JPEG", quality=80, progressive=True, subsampling=0)
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _coded_image("DCTDecode", out.getvalue()).replace(
                       b"/Width 100 /Height 100 /ColorSpace /DeviceGray",
                       f"/Width {side} /Height {height} /ColorSpace /DeviceRGB".encode())]
    elif kind == "smask_jpx":
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _small_image("/SMask 6 0 R"), _coded_image("JPXDecode", _jpx_data(side, real=real))]
    elif kind in ("jp2_box_far", "jp2_fake_siz"):
        box = (b"<x>" + b" " * 100_000 + b"</x>" if kind == "jp2_box_far" else
               b"<x>\xff\x4f\xff\x51\x00\x29\x00\x00" + (10).to_bytes(4, "big") * 2 + bytes(8) + b"</x>")
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _coded_image("JPXDecode", _jp2_with_box(_jpx_data(side, real=real), box))]
    elif kind == "jpx_filter_chain":
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _coded_image("FlateDecode /JPXDecode", zlib.compress(_jpx_data(side, real=real)), array=True)]
    elif kind == "smask_jpx_chain":
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _small_image("/SMask 6 0 R"),
                   _coded_image("ASCIIHexDecode /JPXDecode", _jpx_data(side, real=real).hex().encode() + b">", array=True)]
    elif kind == "mask_jpx":
        stencil = _coded_image("JPXDecode", _jpx_data(side, real=real)).replace(
            b"/ColorSpace /DeviceGray /BitsPerComponent 8", b"/ImageMask true /BitsPerComponent 1")
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _small_image("/Mask 6 0 R"), stencil]
    elif kind == "extg_smask_group":
        objects = [page.format(res="<< /ExtGState << /GS0 << /SMask << /S /Luminosity /G 5 0 R >> >> >> >>",
                               extra="").encode(),
                   _stream(b"q /GS0 gs 0 0 612 792 re f Q"),
                   _stream(draw, "/Type /XObject /Subtype /Form /BBox [0 0 612 792] /Group << /S /Transparency "
                                 "/CS /DeviceGray >> /Resources << /XObject << /Im1 6 0 R >> >>"),
                   _small_image("/SMask 7 0 R"), big]
    elif kind == "content_bomb":
        # A content stream of side^2 blanks: pdfium inflates it whole when the page loads.
        objects = [page.format(res="<< >>", extra="").encode(), _flate_stream(b" ", side * side, b"0 0 1 rg 0 0 9 9 re f")]
    elif kind == "inline_huge":
        data = _gray_image(side, side)
        data = data[data.index(b"stream\n") + 7:data.rindex(b"\nendstream")]
        objects = [page.format(res="<< >>", extra="").encode(),
                   _stream(b"q 612 0 0 792 0 0 cm BI /W %d /H %d /BPC 8 /CS /G /F /Fl ID " % (side, side) + data + b"\nEI Q")]
    elif kind == "icc_bomb":
        # An ICC profile of side^2 bytes: pdfium inflates it when the page loads its colour space.
        objects = [page.format(res="<< /ColorSpace << /CS0 [/ICCBased 5 0 R] >> >>", extra="").encode(),
                   _stream(b"/CS0 cs 0.5 sc 0 0 612 792 re f"), _flate_stream(b"\0", side * side, b"", "/N 1")]
    elif kind in ("pattern_progressive", "smaskgroup_progressive"):
        # A progressive JPEG (its header says side x side; only the header is there) drawn in a tiling-pattern cell, or
        # in a soft-mask group: pdfium decodes it whole wherever it is drawn.
        progressive = _coded_image("DCTDecode", _jpeg_header(side, side, progressive=True))
        if kind == "pattern_progressive":
            objects = [page.format(res="<< /Pattern << /P1 5 0 R >> >>", extra="").encode(),
                       _stream(b"/Pattern cs /P1 scn 0 0 612 792 re f"),
                       _stream(draw, "/Type /Pattern /PatternType 1 /PaintType 1 /TilingType 1 /BBox [0 0 612 792] "
                                     "/XStep 612 /YStep 792 /Resources << /XObject << /Im1 6 0 R >> >>"), progressive]
        else:
            objects = [page.format(res="<< /ExtGState << /GS0 << /SMask << /S /Luminosity /G 5 0 R >> >> >> >>",
                                   extra="").encode(),
                       _stream(b"q /GS0 gs 0 0 612 792 re f Q"),
                       _stream(draw, "/Type /XObject /Subtype /Form /BBox [0 0 612 792] /Group << /S /Transparency "
                                     "/CS /DeviceGray >> /Resources << /XObject << /Im1 6 0 R >> >>"), progressive]
    elif kind == "black_scan":
        # A legal page that is all black: one side x side*1.414 black picture over the whole page.
        height = round(side * 1.4142)
        out = io.BytesIO()
        Image.new("L", (side, height), 0).save(out, "JPEG", quality=80)
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _coded_image("DCTDecode", out.getvalue()).replace(
                       b"/Width 100 /Height 100", f"/Width {side} /Height {height}".encode())]
    elif kind == "ccitt_lie":
        # A CCITT image whose parameters say 65,000^2 over 64 bytes: no reader can decode it.
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _stream(b"\x00" * 64, "/Type /XObject /Subtype /Image /Width 100 /Height 100 /ImageMask true "
                                          "/Filter /CCITTFaxDecode /DecodeParms << /K -1 /Columns 65000 /Rows 65000 >>")]
    elif kind == "jpx_scan":
        # A legal page: an A4 RGB JPEG 2000 of side x side*1.414 drawn on the whole page, as an archive scans it.
        height = round(side * 1.4142)
        out = io.BytesIO()
        scan = scan_image(SCAN_LINES, dpi=round(side / 8.27)).convert("RGB").resize((side, height))
        scan.save(
            out, "JPEG2000", irreversible=True, tile_size=(1024, 1024), quality_mode="rates", quality_layers=[200])
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _coded_image("JPXDecode", out.getvalue()).replace(
                       b"/Width 100 /Height 100 /ColorSpace /DeviceGray", f"/Width {side} /Height {height} /ColorSpace /DeviceRGB".encode())]
    elif kind == "smask_twice":
        objects = [page.format(res="<< /XObject << /Im1 5 0 R /Fm1 7 0 R >> >>", extra="").encode(),
                   _stream(draw + b" q /Fm1 Do Q"), _small_image("/SMask 6 0 R"), big,
                   _stream(draw, "/Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /XObject << /Im1 5 0 R >> >>")]
    elif kind == "annot_states":
        objects = [page.format(res="<< >>", extra="/Annots [5 0 R]").encode(), _stream(b""),
                   b"<< /Type /Annot /Subtype /Stamp /Rect [0 0 612 792] /F 4 /AS /On /AP << /N << /On 6 0 R >> >> >>",
                   _stream(draw, "/Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /XObject << /Im1 7 0 R >> >>"),
                   _small_image("/SMask 8 0 R"), big]
    elif kind == "pattern_smask":
        objects = [page.format(res="<< /Pattern << /P1 5 0 R >> >>", extra="").encode(),
                   _stream(b"/Pattern cs /P1 scn 0 0 612 792 re f"),
                   _stream(draw, "/Type /Pattern /PatternType 1 /PaintType 1 /TilingType 1 /BBox [0 0 612 792] "
                                 "/XStep 612 /YStep 792 /Resources << /XObject << /Im1 6 0 R >> >>"),
                   _small_image("/SMask 7 0 R"), big]
    elif kind == "type3_smask":
        objects = [page.format(res="<< /Font << /F1 5 0 R >> >>", extra="").encode(),
                   _stream(b"BT /F1 600 Tf 0 100 Td (a) Tj ET"),
                   b"<< /Type /Font /Subtype /Type3 /FontBBox [0 0 1000 1000] /FontMatrix [0.001 0 0 0.001 0 0] "
                   b"/CharProcs << /a 6 0 R >> /Encoding << /Type /Encoding /Differences [97 /a] >> /FirstChar 97 "
                   b"/LastChar 97 /Widths [1000] /Resources << /XObject << /Im1 7 0 R >> >> >>",
                   _stream(b"1000 0 d0 q 1000 0 0 1000 0 0 cm /Im1 Do Q"), _small_image("/SMask 8 0 R"), big]
    elif kind in ("kids_junk_first", "kids_dup_innocent"):
        kids = "[7 0 R 3 0 R] /Count 2" if kind == "kids_junk_first" else "[7 0 R 7 0 R 3 0 R] /Count 3"
        extra = b"<< /Foo 1 >>" if kind == "kids_junk_first" else (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << >> /Contents 4 0 R >>")
        head = [head[0], f"<< /Type /Pages /Kids {kids} >>".encode()]
        objects = [page.format(res="<< /XObject << /Im1 5 0 R >> >>", extra="").encode(), _stream(draw),
                   _small_image("/SMask 6 0 R"), big, extra]
    else:
        raise ValueError(kind)
    pdf = _pdf([*head, *objects])
    if kind.startswith("kids_"):
        # Without a cross-reference table both readers rebuild the file, and then number its pages differently.
        pdf = pdf[:pdf.index(b"xref")] + b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"
    return pdf


def with_page_between(outer: bytes, inner: bytes, after: int = 1) -> bytes:
    """``outer``'s pages with ``inner``'s first page put after its page ``after``: a bad page inside a good document."""
    import pypdfium2

    out = pypdfium2.PdfDocument(outer)
    out.import_pages(pypdfium2.PdfDocument(inner), [0], index=after)
    buffer = io.BytesIO()
    out.save(buffer)
    return buffer.getvalue()


def _jpx_data(side: int, *, real: bool) -> bytes:
    """A JPEG 2000 codestream of ``side`` x ``side``: its header only, or a real JP2 file of flat gray (``real``)."""
    if not real:
        return _jpx_header(side, side)
    out = io.BytesIO()
    Image.new("L", (side, side), 128).save(out, "JPEG2000", irreversible=True, tile_size=(2048, 2048),
                                          quality_mode="rates", quality_layers=[200])
    return out.getvalue()


def _jp2_with_box(code: bytes, payload: bytes) -> bytes:
    """``code`` (a raw codestream, or a JP2 file) as a JP2 file with an XML box of ``payload`` before ``jp2c``."""
    xml = (8 + len(payload)).to_bytes(4, "big") + b"xml " + payload
    if not code.startswith(b"\x00\x00\x00\x0cjP  "):
        signature = b"\x00\x00\x00\x0cjP  \r\n\x87\n" + b"\x00\x00\x00\x14ftypjp2 \x00\x00\x00\x00jp2 "
        return signature + xml + (8 + len(code)).to_bytes(4, "big") + b"jp2c" + code
    at = 0
    while at < len(code):
        length = int.from_bytes(code[at:at + 4], "big") or len(code) - at
        if code[at + 4:at + 8] == b"jp2c":
            return code[:at] + xml + code[at:]
        at += length
    raise ValueError("no jp2c box")


def pattern_background_scan_pdf(lines: list[str], cell_side: int) -> bytes:
    """A scan of ``lines`` drawn over a tiled background whose pattern cell is a ``cell_side`` x ``cell_side`` gray
    image (real data, Flate): the page a decorative tiled background makes."""
    compressor = zlib.compressobj(9)
    row = b"\xe0" * cell_side
    cell = b"".join(compressor.compress(row) for _ in range(cell_side)) + compressor.flush()
    scan = _jpeg(scan_image(lines))
    width, height = scan_image(lines).size
    return _pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Pattern << /P1 5 0 R >> /XObject << /Im2 7 0 R >> >> /Contents 4 0 R >>",
        _stream(b"/Pattern cs /P1 scn 0 0 595 842 re f q 595 0 0 842 0 0 cm /Im2 Do Q"),
        _stream(b"q 297 0 0 421 0 0 cm /Im1 Do Q",
                "/Type /Pattern /PatternType 1 /PaintType 1 /TilingType 1 /BBox [0 0 297 421] /XStep 297 /YStep 421 "
                "/Resources << /XObject << /Im1 6 0 R >> >>"),
        f"<< /Type /XObject /Subtype /Image /Width {cell_side} /Height {cell_side} /ColorSpace /DeviceGray "
        f"/BitsPerComponent 8 /Filter /FlateDecode /Length {len(cell)} >>\nstream\n".encode() + cell + b"\nendstream",
        f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} /ColorSpace /DeviceGray "
        f"/BitsPerComponent 8 /Filter /DCTDecode /Length {len(scan)} >>\nstream\n".encode() + scan + b"\nendstream",
    ])


def indic_fonts() -> dict[str, str] | None:
    """Noto Sans Devanagari, Tamil and Bengali with Noto Sans for Latin (``fonts-noto-core``), when they and Pillow's
    complex-script layout (raqm, which loads FriBiDi) are there; None otherwise. Without raqm the vowel signs land in
    the wrong place and a page is not Hindi."""
    import glob

    from PIL import features

    def found(name: str) -> str | None:
        paths = sorted(glob.glob(f"/usr/share/fonts/**/{name}-Regular.ttf", recursive=True))
        return paths[0] if paths else None

    names = ("NotoSansDevanagari", "NotoSansTamil", "NotoSansBengali", "NotoSans")
    fonts = {name: found(name) for name in names}
    if not features.check("raqm") or None in fonts.values():
        return None
    return fonts  # type: ignore[return-value]


def indic_scan_image(
    lines: list[str], fonts: dict[str, str], script: str = "NotoSansDevanagari", dpi: int = 200
) -> Image.Image:
    """A page image of ``lines``, 12 pt: Indic runs (U+0900-U+0DFF) in ``script``'s font, the rest in Noto Sans."""
    import re

    image = Image.new("L", (int(A4[0] / 72 * dpi), int(A4[1] / 72 * dpi)), 255)
    draw = ImageDraw.Draw(image)
    size = int(12 / 72 * dpi)
    indic = ImageFont.truetype(fonts[script], size, layout_engine=ImageFont.Layout.RAQM)
    latin = ImageFont.truetype(fonts["NotoSans"], size, layout_engine=ImageFont.Layout.RAQM)
    y = int(dpi * 0.9)
    for line in lines:
        x = int(dpi * 0.8)
        for run in re.findall(r"[\u0900-\u0dff][\u0900-\u0dff\s]*|[^\u0900-\u0dff]+", line):
            font = indic if re.match(r"[\u0900-\u0dff]", run) else latin
            draw.text((x, y), run, fill=0, font=font)
            x += int(draw.textlength(run, font=font))
        y += size * 2
    return image


def indic_scan_pdf(
    lines: list[str], fonts: dict[str, str], script: str = "NotoSansDevanagari", layer: list[str] | None = None
) -> bytes:
    """``indic_scan_image`` as a scanned page; with ``layer``, also a visible text layer (white, in the margin) that is
    not what the page shows, as a legacy-font PDF has."""
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=A4)
    pdf.drawImage(ImageReader(io.BytesIO(_jpeg(indic_scan_image(lines, fonts, script)))), 0, 0, *A4)
    if layer:
        text = pdf.beginText(50, 40)
        text.setFont("Helvetica", 4)
        text.setFillColorRGB(1, 1, 1)
        for line in layer:
            text.textLine(line)
        pdf.drawText(text)
    pdf.showPage()
    pdf.save()
    return buf.getvalue()
