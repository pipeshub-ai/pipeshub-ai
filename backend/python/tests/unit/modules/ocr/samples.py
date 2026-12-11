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
