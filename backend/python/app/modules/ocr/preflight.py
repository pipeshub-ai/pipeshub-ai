"""Caps checked before any page is rasterised: the page count, and the pixels of each page's images together.

Pixel sizes come from the image dictionaries, so a decompression bomb (a 300 KB file that inflates to gigabytes)
is refused in milliseconds without being decoded. The cap is on a page's images together, not on its largest one: a
page renders with all its images decoded at once, so forty images each under the cap cost forty times one. The
images an annotation's appearance draws count too: the page is rendered with its annotations.

pdfium's page objects show an image's own size only, so what an image hides and the renderer decodes in full is
read from the PDF's objects (``HiddenPixels``), counted at the size decoded, measured rendering each at the OCR
raster:
- a soft mask (8-bit): a 100 x 100 image over a 40,000^2 soft mask took 1.6 GB (20,000^2: 0.4 GB);
- a stencil mask (1 bit a pixel, counted as an eighth): 40,000^2 took 0.26 GB;
- a JPEG 2000 whose codestream is larger than its dictionary says: 20,000^2 behind a 100 x 100 dictionary took 2 GB.
These count wherever the image is drawn: by the page, a form, an annotation's appearance, a tiling-pattern cell, a
Type 3 glyph or a soft-mask group, and a JPEG 2000 is read behind any filters before ``/JPXDecode``. The images
themselves in pattern cells, Type 3 glyphs and soft-mask groups are not counted, because their render stays bounded
by the raster cap (40,000^2: 0.16 and 0.12 GB), nor is a JPEG larger than its dictionary (40,000^2: 0.04 GB).
pdfium and pikepdf can read a malformed page tree differently (pikepdf drops entries that are not pages and repeats of
one page, pdfium keeps them): when they count different pages, every page is charged the most any page hides. The
same walk gives each page's decode in bytes, the pdfium process's estimate (``page_cost``). The pages are loaded in
the pdfium process, whose memory limit holds what this misses (``render``). Run in a parse worker.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from app.modules.ocr.limits import OcrLimits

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


def preflight(
    pdf: bytes | str, max_pages: int, max_page_mpixels: float, candidates: list[int] | None = None,
    limits: OcrLimits | None = None,
) -> Preflight:
    """Which of ``candidates`` (default: every page) may be OCR'd under the caps. Module level: it runs in a worker;
    the pages are loaded in the pdfium process (``render.contained_pages``), so a page that inflates when it loads
    ends that process only, and is named."""
    from app.modules.ocr.limits import limits_from_env
    from app.modules.ocr.render import ContainedPages

    allowed: list[int] = []
    skipped: dict[int, str] = {}
    limit = max_page_mpixels * 1_000_000
    with ContainedPages(pdf, "inspect", limits or limits_from_env()) as pages:
        total = pages.page_count
        if pages.problem:
            import logging

            fields = {k: v for k, v in pages.problem.items() if k != "event"}
            logging.getLogger(__name__).warning(str(pages.problem["event"]), extra=fields)
        for number in sorted(set(candidates)) if candidates is not None else range(1, total + 1):
            if not 1 <= number <= total:
                continue
            if len(allowed) >= max_pages:
                skipped[number] = "page_cap"
                continue
            reply = pages(number)
            if isinstance(reply, str):
                skipped[number] = reply
            elif "pixels" not in reply:
                skipped[number] = "unreadable_page"
            elif int(reply["pixels"]) > limit:  # type: ignore[arg-type]
                skipped[number] = "image_too_large"
            else:
                allowed.append(number)
    return Preflight(total, tuple(allowed), skipped)


def _pixels(image: object) -> int:
    width, height = image.get_px_size()  # type: ignore[attr-defined]
    return int(width) * int(height)


def _annotation_pixels(document: object, page: object) -> int:
    """The pixels of the images the page's annotations draw in their appearance streams, nested forms included."""
    import pypdfium2
    import pypdfium2.raw as pdfium_c

    pixels = 0
    for index in range(pdfium_c.FPDFPage_GetAnnotCount(page.raw)):  # type: ignore[attr-defined]
        annot = pdfium_c.FPDFPage_GetAnnot(page.raw, index)  # type: ignore[attr-defined]
        if not annot:
            continue
        try:
            for position in range(pdfium_c.FPDFAnnot_GetObjectCount(annot)):
                raw = pdfium_c.FPDFAnnot_GetObject(annot, position)
                if not raw:
                    continue
                obj = pypdfium2.PdfObject(raw, page=page, pdf=document)
                if obj.type == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                    pixels += _pixels(obj)
                elif obj.type == pdfium_c.FPDF_PAGEOBJ_FORM:
                    pixels += sum(_pixels(inner) for inner in page.get_objects(  # type: ignore[attr-defined]
                        filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE], max_depth=MAX_FORM_DEPTH, form=obj, level=1,
                    ))
        finally:
            pdfium_c.FPDFPage_CloseAnnot(annot)
    return pixels


class HiddenPixels:
    """The pixels a page decodes that its page objects do not show (module docstring), from the PDF's objects with
    pikepdf. Nothing is decoded; a JPEG 2000 header is read from the first bytes of its stream. A document pikepdf
    cannot open counts none (pdfium already opened it; the renderer's memory limit still holds)."""

    def __init__(self, pdf: bytes | str, page_count: int) -> None:
        _DCT_READ.clear()
        self._pdf = None
        self._pages: list[object] = []
        self._fallback: Cost | None = None
        # What kept the count from being exact, for the worker to log (this runs in the pdfium process).
        self.problem: dict[str, object] | None = None
        try:
            import io

            import pikepdf

            opened = pikepdf.open(io.BytesIO(pdf) if isinstance(pdf, bytes) else pdf)
            try:
                pages = [page.obj for page in opened.pages]
            except Exception:
                opened.close()  # no page read: the cost stays unknown, not zero
                raise
            self._pdf, self._pages = opened, pages
        except Exception as exc:  # pdfium opened it; the caps it reads and the pdfium process's limit still hold
            self.problem = {"event": "ocr.preflight_hidden_unread", "error_class": type(exc).__name__}
            return
        if len(self._pages) != page_count:
            costs = [page_cost(page) for page in self._pages] or [(0, 0, 0)]
            self._fallback = (max(c[0] for c in costs), max(c[1] for c in costs), max(c[2] for c in costs))
            self.problem = {"event": "ocr.preflight_page_tree_mismatch", "pages": page_count,
                            "pages_walked": len(self._pages)}

    def close(self) -> None:
        if self._pdf is not None:
            self._pdf.close()

    def pixels(self, index: int) -> int:
        """Hidden pixels of the 0-based page ``index`` as pdfium numbers its pages."""
        return self._cost(index)[0]

    def decoded_bytes(self, index: int) -> tuple[int, int] | None:
        """What rendering the page decodes, in bytes, and the JPEG 2000 part of it (``page_cost``), for the pdfium
        process's estimate; None when pikepdf could not read the file."""
        # A page tree the two read differently gets the most any page holds, as in the pixel count: pdfium drops an
        # image it cannot allocate without a word, so an estimate too low would lose it unseen.
        if self._pdf is None:
            return None
        cost = self._cost(index)
        return cost[1], cost[2]

    def _cost(self, index: int) -> Cost:
        if self._fallback is not None:
            return self._fallback
        if not 0 <= index < len(self._pages):
            return (0, 0, 0)
        return page_cost(self._pages[index])


def _get(obj: object, key: str) -> object:
    try:
        return obj.get(key) if obj is not None else None  # type: ignore[attr-defined]
    except Exception:
        return None


def _as_list(obj: object) -> list[object]:
    import pikepdf

    try:
        return list(obj) if isinstance(obj, pikepdf.Array) else []  # type: ignore[call-overload]
    except Exception:
        return []


_KIND_OF_OPERATOR: Final = {"Do": "/XObject", "gs": "/ExtGState", "Tf": "/Font", "scn": "/Pattern", "SCN": "/Pattern"}


def _items(dictionary: object, used: set[str] | None = None, kind: str = "") -> list[object]:
    """The values of ``dictionary``; only those under a name in ``used`` for the resource category ``kind`` (a name
    is per category: ``/Im`` a font is not ``/Im`` an image), when given."""
    try:
        return [dictionary[key] for key in dictionary  # type: ignore[attr-defined,index]
                if used is None or f"{kind}{key}" in used] if dictionary is not None else []
    except Exception:
        return []


def _appearances(appearance: object, state: object = None) -> list[object]:
    """An annotation's normal appearance: one stream, or of a dictionary of states the one ``state`` (its /AS) names;
    every state when it names none of them."""
    import pikepdf

    if isinstance(appearance, pikepdf.Stream):
        return [appearance]
    if isinstance(appearance, pikepdf.Dictionary):
        chosen = _get(appearance, str(state)) if state is not None else None
        if isinstance(chosen, pikepdf.Stream):
            return [chosen]
        return [stream for stream in _items(appearance) if isinstance(stream, pikepdf.Stream)]
    return []


# The objects a page's walk has reached; for an image reached only where pdfium draws it within the raster (a
# pattern cell, a glyph, a soft-mask group), what it was charged there, so a later visible draw adds the rest.
Seen = dict[tuple[int, int], "Cost | None"]


def _first_visit(obj: object, seen: Seen) -> bool:
    key = getattr(obj, "objgen", (0, 0))
    if key == (0, 0):
        return True
    if key in seen:
        return False
    seen[key] = None
    return True


def _size(image: object) -> int:
    try:
        return max(0, int(_get(image, "/Width"))) * max(0, int(_get(image, "/Height")))  # type: ignore[arg-type]
    except Exception:
        return 0


Cost = tuple[int, int, int]


def page_cost(page: object) -> Cost:
    """For one page dictionary: the pixels its images hide from its page objects (counted by the pre-flight); the
    bytes rendering it decodes (the pdfium process's estimate); and of those, the bytes of JPEG 2000 images drawn as
    page objects, which pdfium decodes at a lower resolution when they are drawn smaller (``render.page_estimate``).
    An image is counted once however often it is reached."""
    seen: Seen = {}
    total = _resources_cost(_get(page, "/Resources"), seen, 0, visible=True, used=_drawn_names(page))
    for annot in _as_list(_get(page, "/Annots")):
        for stream in _appearances(_get(_get(annot, "/AP"), "/N"), _get(annot, "/AS")):
            total = _plus(total, _resources_cost(_get(stream, "/Resources"), seen, 0, visible=True,
                                                 used=_drawn_names(stream)))
    return total


# The operators that name a resource: an XObject (Do), a graphics state (gs), a font (Tf), a pattern (scn, SCN).
_NAMING_OPERATORS = "Do gs Tf scn SCN"


def _drawn_names(holder: object) -> set[str] | None:
    """The resource names ``holder``'s content (a page's, or a form's, pattern's or group's stream) draws with, so
    resources shared by several pages are charged to the pages that use them; None, every resource counted, when the
    content cannot be read whole (a Type 3 font's glyphs, a stream pikepdf cannot parse or warns on: past such a
    token a renderer may still draw what this parse missed)."""
    import warnings

    import pikepdf

    # A page's content is its /Contents stream or streams, each parsed alone: a token split across two warns, so
    # counts everything. (Parsed as a page, pikepdf reports errors only in the file's warnings.)
    contents = _get(holder, "/Contents") if not isinstance(holder, pikepdf.Stream) else holder
    streams = [contents] if isinstance(contents, pikepdf.Stream) else _as_list(contents)
    if not streams or not all(isinstance(stream, pikepdf.Stream) for stream in streams):
        return None
    names: set[str] = set()
    for stream in streams:
        try:
            with warnings.catch_warnings(record=True) as problems:
                warnings.simplefilter("always")
                operations = pikepdf.parse_content_stream(stream, _NAMING_OPERATORS)
        except Exception:
            return None
        if problems:
            return None
        names.update(f"{_KIND_OF_OPERATOR.get(str(operator), '')}{o}" for operands, operator in operations
                     for o in operands if isinstance(o, pikepdf.Name))
    return names


# A form reached only within the raster so far (in a pattern cell, a glyph or a soft-mask group).
_HIDDEN_FORM: Final = (-1, -1, -1)


def _form_visit(form: object, seen: Seen, *, visible: bool) -> bool:
    """Whether to walk ``form``: the first time, and again when it is drawn visibly after only within the raster (its
    images then cost their full decode, ``_image_visit``)."""
    key = getattr(form, "objgen", (0, 0))
    if key == (0, 0):
        return True
    if key not in seen:
        seen[key] = None if visible else _HIDDEN_FORM
        return True
    if visible and seen[key] == _HIDDEN_FORM:
        seen[key] = None
        return True
    return False


def _image_visit(image: object, seen: Seen, *, visible: bool) -> Cost:
    """What reaching ``image`` adds: its cost the first time; drawn visibly after only within the raster, the rest of
    its decode; else nothing (an image is counted once, at the most it costs)."""
    key = getattr(image, "objgen", (0, 0))
    if key != (0, 0) and key in seen:
        hidden = seen[key]
        if not visible or hidden is None:
            return (0, 0, 0)
        cost = _image_cost(image, visible=True)
        seen[key] = None
        return max(0, cost[0] - hidden[0]), max(0, cost[1] - hidden[1]), max(0, cost[2] - hidden[2])
    cost = _image_cost(image, visible=visible)
    if key != (0, 0):
        seen[key] = None if visible else cost
    return cost


def _plus(a: Cost, b: Cost) -> Cost:
    return a[0] + b[0], a[1] + b[1], a[2] + b[2]


def _resources_cost(
    resources: object, seen: Seen, depth: int, *, visible: bool, used: set[str] | None = None,
) -> Cost:
    """``page_cost`` of ``resources``, walking the forms they draw (whose images are page objects: ``visible``) and
    the tiling-pattern cells, Type 3 glyphs and soft-mask groups (whose images pdfium draws within the raster, so
    only what they hide counts). Only the resources ``used`` names, all of them when it is None."""
    total: Cost = (0, 0, 0)
    if resources is None or depth > MAX_FORM_DEPTH:
        return total
    for xobject in _items(_get(resources, "/XObject"), used, "/XObject"):
        subtype = str(_get(xobject, "/Subtype"))
        if subtype == "/Image":
            total = _plus(total, _image_visit(xobject, seen, visible=visible))
            continue
        if subtype == "/Form" and not _form_visit(xobject, seen, visible=visible):
            continue
        if subtype != "/Form" and not _first_visit(xobject, seen):
            continue
        if subtype == "/Form":
            total = _plus(total, _resources_cost(_get(xobject, "/Resources"), seen, depth + 1, visible=visible,
                                                 used=_drawn_names(xobject)))
    inner = [p for p in _items(_get(resources, "/Pattern"), used, "/Pattern") if _first_visit(p, seen)]
    inner += [f for f in _items(_get(resources, "/Font"), used, "/Font")
              if str(_get(f, "/Subtype")) == "/Type3" and _first_visit(f, seen)]
    for state in _items(_get(resources, "/ExtGState"), used, "/ExtGState"):
        group = _get(_get(state, "/SMask"), "/G")
        if group is not None and _form_visit(group, seen, visible=False):
            inner.append(group)
    for holder in inner:
        total = _plus(total, _resources_cost(_get(holder, "/Resources"), seen, depth + 1, visible=False,
                                             used=_drawn_names(holder)))
    return total


# OpenJPEG decodes a JPEG 2000 image into 32-bit samples per component, and pdfium then keeps 8-bit ones: 5 bytes
# a sample (measured: an A4 RGB page at 600 dpi, 34.8 MP, took 540 MB to render).
_JPX_BYTES_PER_SAMPLE: Final = 5
_COMPONENTS: Final = {"/DeviceGray": 1, "/CalGray": 1, "/Indexed": 3, "/DeviceRGB": 3, "/CalRGB": 3, "/Lab": 3,
                      "/DeviceCMYK": 4, "/Separation": 1}


def _image_cost(image: object, *, visible: bool) -> Cost:
    """What decoding ``image`` costs beyond its dictionary's size, in pixels: its soft mask (8-bit), its stencil mask
    (1 bit a pixel, an eighth), and a JPEG 2000 codestream larger than the dictionary says. And what it decodes, in
    bytes: all of it when ``visible`` or decoded whole anywhere, else only that hidden part; and the part of that a
    visible JPEG 2000 is."""
    hidden_px = hidden_bytes = 0
    soft = _get(image, "/SMask")
    if soft is not None and str(_get(soft, "/Subtype")) == "/Image":
        hidden_px += _decoded(soft)
        hidden_bytes += _decoded_bytes(soft)
    stencil = _get(image, "/Mask")
    if stencil is not None and str(_get(stencil, "/Subtype")) == "/Image":  # a /Mask array is a colour key, no image
        hidden_px += _decoded(stencil) // 8
        hidden_bytes += _decoded_bytes(stencil)  # packed already when it is an /ImageMask: one bit a pixel
    excess = _decoded(image) - _size(image)
    own = _decoded_bytes(image)
    # pdfium draws a plain picture in a pattern cell, Type 3 glyph or soft-mask group within the raster, but decodes a
    # JPEG 2000 or a progressive JPEG whole wherever it is drawn (measured: a progressive JPEG in a pattern cell took
    # 0.33 GB; its page lost the picture without a word when that was not counted).
    whole = _jpx(image) != (0, 0) or _dct(image)[0] > 0
    if not visible and not whole:
        own = own * excess // max(1, _decoded(image))
    jpx = own if visible and _jpx(image) != (0, 0) else 0
    return hidden_px + excess, hidden_bytes + own, jpx


def _decoded(image: object) -> int:
    """The pixels decoding ``image`` yields: its dictionary's size, or its JPEG 2000 codestream's, or a whole-image
    buffered JPEG's, when larger."""
    return max(_size(image), _jpx(image)[0], _dct(image)[0])


# libjpeg holds every DCT coefficient of a progressive or multi-scan JPEG while it decodes (2 bytes each), as well as
# its output, and pdfium cannot decode such a JPEG at a reduced size. Measured, in bytes a coefficient sample, at 10 to
# 44 MP: grey 3.0, RGB 4:4:4 2.4, RGB 4:2:0 2.8, CMYK 2.3.
_BUFFERED_JPEG_BYTES_PER_SAMPLE: Final = 3


def _decoded_bytes(image: object) -> int:
    pixels, components = _jpx(image)
    if pixels or components:
        return max(_size(image), pixels) * max(1, components) * _JPX_BYTES_PER_SAMPLE
    pixels, samples = _dct(image)
    if pixels:
        return int(max(_size(image), pixels) * samples * _BUFFERED_JPEG_BYTES_PER_SAMPLE)
    if _get(image, "/ImageMask") is not None and bool(_get(image, "/ImageMask")):
        width, height = _get(image, "/Width"), _get(image, "/Height")
        try:  # one bit a sample, each row padded to whole bytes
            return (max(0, int(width)) + 7) // 8 * max(0, int(height))  # type: ignore[arg-type]
        except Exception:
            return 0
    return _size(image) * _components(_get(image, "/ColorSpace"))


def _components(space: object) -> int:
    import pikepdf

    if isinstance(space, pikepdf.Array) and len(space) > 0:
        family = str(space[0])
        if family == "/ICCBased":
            try:
                return max(1, min(4, int(_get(space[1], "/N"))))  # type: ignore[arg-type]
            except Exception:
                return 4
        if family == "/DeviceN":
            return max(1, len(_as_list(space[1]) if len(space) > 1 else []))
        return _COMPONENTS.get(family, 4)
    return _COMPONENTS.get(str(space), 1 if space is None else 4)


# The leading filters of a JPEG 2000 stream are decoded only this far: its SIZ marker is in the first bytes.
_JPX_HEAD_BYTES: Final = 1 << 20


def _jpx(image: object) -> tuple[int, int]:
    """(width x height, components) from a JPEG 2000 codestream's SIZ marker; (0, 0) when the image is not one, or
    it cannot be read. pdfium applies the filters before ``/JPXDecode`` first, so they are undone here too."""
    import pikepdf

    filters = _get(image, "/Filter")
    names = [str(f) for f in filters] if isinstance(filters, pikepdf.Array) else [str(filters)]
    if "/JPXDecode" not in names:
        return 0, 0
    try:
        data = bytes(image.read_raw_bytes())  # type: ignore[attr-defined]
        for name in names[:names.index("/JPXDecode")]:
            data = _undo(name, data)
        return _jpx_size(data)
    except Exception:
        return 0, 0


def _dct(image: object) -> tuple[int, float]:
    """(Width x height, coefficient samples a pixel) of a JPEG that libjpeg decodes buffered whole (progressive, or
    in several scans), from its frame header; (0, 0) for any other image. Read once per image of a document."""
    import pikepdf

    filters = _get(image, "/Filter")
    names = [str(f) for f in filters] if isinstance(filters, pikepdf.Array) else [str(filters)]
    if "/DCTDecode" not in names:
        return 0, 0.0
    key = getattr(image, "objgen", (0, 0))
    if key != (0, 0) and key in _DCT_READ:
        return _DCT_READ[key]
    try:
        data = bytes(image.read_raw_bytes())  # type: ignore[attr-defined]
        for name in names[:names.index("/DCTDecode")]:
            data = _undo(name, data)
        found = _buffered_jpeg(data)
    except Exception:
        found = (0, 0.0)
    if key != (0, 0):
        _DCT_READ[key] = found
    return found


# ``_dct`` of the images of the document ``HiddenPixels`` reads, by object (emptied for each document).
_DCT_READ: dict[tuple[int, int], tuple[int, float]] = {}


def _buffered_jpeg(data: bytes) -> tuple[int, float]:
    if not data.startswith(b"\xff\xd8"):
        return 0, 0.0
    frame: tuple[int, float, bool] | None = None
    at = 2
    while at + 4 <= len(data) and data[at] == 0xFF:
        marker = data[at + 1]
        if marker == 0xFF:  # fill byte
            at += 1
            continue
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            at += 2
            continue
        length = int.from_bytes(data[at + 2:at + 4], "big")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):  # SOFn: the frame
            segment = data[at + 4:at + 2 + length]
            height, width, count = int.from_bytes(segment[1:3], "big"), int.from_bytes(segment[3:5], "big"), segment[5]
            factors = [(segment[7 + 3 * i] >> 4, segment[7 + 3 * i] & 0x0F) for i in range(count)]
            widest = max(h for h, _ in factors) * max(v for _, v in factors)
            frame = (width * height, sum(h * v for h, v in factors) / max(1, widest), marker in (0xC2, 0xC6, 0xCA, 0xCE))
        if marker == 0xDA:  # the first scan: entropy-coded data follows
            break
        at += 2 + length
    if frame is None:
        return 0, 0.0
    # A 0xFF in entropy-coded data is stuffed (0xFF00), so every 0xFFDA from the first scan on is a scan; one inside a
    # metadata segment before it (an embedded thumbnail) is not.
    if frame[2] or data.count(b"\xff\xda", at) > 1:
        return frame[0], frame[1]
    return 0, 0.0


def _undo(name: str, data: bytes) -> bytes:
    """``data`` with one generic filter undone, at most ``_JPX_HEAD_BYTES`` of it."""
    import base64
    import binascii
    import zlib

    if name in ("/FlateDecode", "/Fl"):
        return zlib.decompressobj().decompress(data, _JPX_HEAD_BYTES)
    if name in ("/ASCIIHexDecode", "/AHx"):
        import re

        # Read no further than the header needs: digits, with room for whitespace between them, up to the end mark.
        window = data[: 4 * 2 * _JPX_HEAD_BYTES]
        end = window.find(b">")
        text = re.sub(rb"[^0-9a-fA-F]", b"", window if end < 0 else window[:end])[: 2 * _JPX_HEAD_BYTES]
        return binascii.unhexlify(text + (b"0" if len(text) % 2 else b""))  # the kept digits' parity, not the stream's
    if name in ("/ASCII85Decode", "/A85"):
        return base64.a85decode(data.split(b"~>")[0], adobe=False)[:_JPX_HEAD_BYTES]
    raise ValueError(name)


_JP2_SIGNATURE: Final = b"\x00\x00\x00\x0cjP  \r\n\x87\n"
_SOC_SIZ: Final = b"\xff\x4f\xff\x51"


def _jpx_size(data: bytes) -> tuple[int, int]:
    """(Width x height, components) from the SIZ marker that opens a JPEG 2000 codestream: a raw codestream, or the
    ``jp2c`` box of a JP2 file (its boxes walked by their headers, so no other box's bytes are taken for a marker)."""
    if data.startswith(_JP2_SIGNATURE):
        data = _jp2_codestream(data)
    if not data.startswith(_SOC_SIZ) or len(data) < 42:
        return 0, 0
    at = 2  # SIZ: marker, Lsiz, Rsiz, Xsiz, Ysiz, XOsiz, YOsiz, XTsiz, YTsiz, XTOsiz, YTOsiz, Csiz
    width = int.from_bytes(data[at + 6:at + 10], "big") - int.from_bytes(data[at + 14:at + 18], "big")
    height = int.from_bytes(data[at + 10:at + 14], "big") - int.from_bytes(data[at + 18:at + 22], "big")
    components = int.from_bytes(data[at + 38:at + 40], "big")
    return max(0, width) * max(0, height), max(1, components)


def _jp2_codestream(data: bytes) -> bytes:
    """The payload of a JP2 file's first ``jp2c`` box, or b"" when it has none."""
    at = 0
    while at + 8 <= len(data):
        length, kind, header = int.from_bytes(data[at:at + 4], "big"), data[at + 4:at + 8], 8
        if length == 1:  # a 64-bit length follows the type
            if at + 16 > len(data):
                return b""
            length, header = int.from_bytes(data[at + 8:at + 16], "big"), 16
        elif length == 0:  # the last box: to the end of the file
            length = len(data) - at
        if length < header:
            return b""
        if kind == b"jp2c":
            return data[at + header:at + length]
        at += length
    return b""
