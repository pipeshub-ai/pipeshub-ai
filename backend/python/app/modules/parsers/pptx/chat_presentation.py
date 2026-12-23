"""A PowerPoint deck attached to a chat message, read into blocks inside a parse worker.

Runs in a parse worker process (``parse_pool.submit_dedicated``), never in the query service: it allocates as much as
the deck asks for, and the service's event loop must keep turning for everyone else. The heavy imports (python-pptx,
lxml, Pillow) happen inside :func:`presentation_to_blocks`, so unpickling the function in a worker costs little.

This is python-pptx, not Docling. Docling's PowerPoint backend is a python-pptx walk too, but importing it loads torch
(10 to 20 s on a cold worker, about 1 GB resident), and on the same deck it drops SmartArt text that this reader keeps.
Indexing borrows this reader's rows for scatter and bubble charts (``pptx_parser.powerpoint_format``). The drift test
(``test_chat_presentation_fidelity.py``) pins that this reader keeps every piece of text the indexing path keeps.

Every refusal is a :class:`PresentationRefused` with a reason the route turns into a message. Nothing here names the
file or logs its content.
"""
from __future__ import annotations

import base64
import codecs
import contextlib
import errno
import importlib
import io
import re
import zipfile
import zlib
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from app.models.blocks import BlocksContainer

_PRESENTATION_PART = "ppt/presentation.xml"
_SLIDE_PART = re.compile(r"ppt/slides/slide\d+\.xml")
_XML_CHUNK_BYTES = 64 * 1024
# zipfile parses the whole central directory before anything can be counted (as in ``ooxml_repair``).
_MAX_DIRECTORY_BYTES = 4 * 1024 * 1024
_DIAGRAM_URI = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
# What tells a slide's notes from its own text; indexing writes the same words (``docling_doc_to_blocks``).
SPEAKER_NOTES_PREFIX = "Speaker notes: "
_DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
# What the read imports; ``_read`` loads them before it sets the memory limit.
_READER_MODULES = ("lxml.etree", "pptx", "pptx.enum.shapes", "PIL.Image", "app.models.blocks", "app.utils.image_utils")
# CPython raises zlib's Z_MEM_ERROR from inflate (its window, allocated on first use) as ``zlib.error`` with this
# prefix, not as ``MemoryError``.
_ZLIB_OUT_OF_MEMORY = "Error -4 "


@dataclass(frozen=True)
class PresentationCaps:
    """The limits one chat deck is read under. Set by the route; see ``app.services.chat_attachments.presentations``."""

    max_slides: int
    max_pictures: int
    max_picture_bytes: int
    max_image_pixels: int
    max_entries: int
    max_uncompressed_bytes: int
    memory_limit_bytes: int
    picture_long_edge_px: int
    picture_part_bytes: int


class PresentationRefused(Exception):
    """The deck was not read. *reason* is one of the route's message keys; *count* is a number it may show;
    *cause* names the exception behind a "malformed" (a type name, never content), for the log."""

    def __init__(self, reason: str, count: int = 0, cause: str = "") -> None:
        super().__init__(reason, count, cause)
        self.reason = reason
        self.count = count
        self.cause = cause


# -- the package, checked before python-pptx reads it ---------------------------------------------------------------


def package_facts(content: bytes, caps: PresentationCaps) -> int:
    """The deck's slide count, from the zip's central directory alone (no member is inflated).

    Cheap enough for the event loop: it reads the directory, which ``_MAX_DIRECTORY_BYTES`` bounds before it is parsed.
    The count is the slide parts themselves, which the document properties (``docProps/app.xml``) can misstate.
    """
    directory_size = _directory_size(content)
    if directory_size is None:
        raise PresentationRefused("not_presentation")
    if directory_size > _MAX_DIRECTORY_BYTES:
        raise PresentationRefused("too_complex")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, ValueError, OSError, EOFError, NotImplementedError) as exc:  # NotImplemented: a version
        raise PresentationRefused("malformed") from exc
    if len(infos) > caps.max_entries or sum(info.file_size for info in infos) > caps.max_uncompressed_bytes:
        raise PresentationRefused("too_complex")
    if any(info.flag_bits & 0x1 for info in infos):
        raise PresentationRefused("encrypted")
    names = {info.filename for info in infos}
    if _PRESENTATION_PART not in names:
        raise PresentationRefused("not_presentation")
    slides = sum(1 for name in names if _SLIDE_PART.fullmatch(name))
    if slides > caps.max_slides:
        raise PresentationRefused("too_many_slides", slides)
    return slides


def _directory_size(content: bytes) -> int | None:
    """The central directory's size, or None when there is no end record (not a zip).

    zipfile reads a ZIP64 end record in place of the classic one when a locator precedes it, so a file could declare
    a small directory here and have zipfile parse a huge one: a deck within the caps never needs ZIP64, so its
    presence counts as over the bound. The size is also taken from where the directory starts and ends, which a
    lying size field cannot shrink.
    """
    tail = content[-(65535 + 22):]
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < 22:
        return None
    # Where zipfile looks for the ZIP64 locator: just before the end record. The same bytes in a comment are text.
    end_record = len(content) - len(tail) + at
    if end_record >= 20 and content[end_record - 20:end_record - 16] == b"PK\x06\x07":
        return _MAX_DIRECTORY_BYTES + 1
    declared = int.from_bytes(tail[at + 12:at + 16], "little")
    start = int.from_bytes(tail[at + 16:at + 20], "little")
    return max(declared, end_record - start) if 0 <= start <= end_record else _MAX_DIRECTORY_BYTES + 1


def _check_xml_parts(archive: zipfile.ZipFile) -> None:
    """Refuse a deck with an XML part that declares a DTD. OOXML never does: a part that does is damaged or an
    entity-expansion attack on the XML parser.

    The parts checked are the ones python-pptx parses as XML: by name (``.xml``, ``.rels``), and any other part whose
    content type is XML, which python-pptx parses whatever it is called. Reads each part only as far as its root
    element. A member that inflates past its declared size needs no pass of its own: zipfile stops at the declared
    size and fails the CRC, and the declared sizes are bounded in ``package_facts``.
    """
    members = [info for info in archive.infolist() if not info.is_dir()]
    by_name = [info for info in members if info.filename.endswith((".xml", ".rels"))]
    for info in by_name:  # [Content_Types].xml among them, before it is parsed below
        _refuse_a_dtd(archive, info)
    try:
        by_type = _xml_by_content_type(archive, [info.filename for info in members])
    except MemoryError:
        raise
    except Exception as exc:  # an unreadable [Content_Types].xml
        if _allocation_refused(exc):
            raise MemoryError("the deck needed more than its memory limit") from exc
        raise PresentationRefused("malformed") from exc
    for info in members:
        if info.filename in by_type and info not in by_name:
            _refuse_a_dtd(archive, info)


def _refuse_a_dtd(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> None:
    try:
        with archive.open(info) as member:
            declared = _declares_dtd(member)
    except MemoryError:
        raise
    except Exception as exc:  # zlib.error, BadZipFile, NotImplementedError (a compression method)
        if _allocation_refused(exc):
            raise MemoryError("the deck needed more than its memory limit") from exc
        raise PresentationRefused("malformed") from exc
    if declared:
        raise PresentationRefused("malformed")


_CONTENT_TYPES_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"


def _xml_by_content_type(archive: zipfile.ZipFile, names: list[str]) -> set[str]:
    """The members whose content type, from ``[Content_Types].xml`` (an override, else the extension's default), is
    XML. Part names are matched without case, as python-pptx matches them."""
    from lxml import etree

    try:
        types = archive.read("[Content_Types].xml")
    except KeyError:
        return set()
    root = etree.fromstring(types, etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False))
    defaults = {
        each.get("Extension", "").lower(): each.get("ContentType", "") for each in root.iter(f"{_CONTENT_TYPES_NS}Default")
    }
    overrides = {
        each.get("PartName", "").lstrip("/").lower(): each.get("ContentType", "")
        for each in root.iter(f"{_CONTENT_TYPES_NS}Override")
    }

    def content_type(name: str) -> str:
        extension = name.rsplit(".", 1)[1].lower() if "." in name.rsplit("/", 1)[-1] else ""
        return overrides.get(name.lower()) or defaults.get(extension, "")

    return {name for name in names if content_type(name).lower().endswith("xml")}


def _xml_encoding(head: bytes) -> str | None:
    """The part's encoding from its first bytes (XML 1.0, appendix F); None for UTF-32, which OOXML never uses."""
    if head.startswith((b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00", b"\x00\x00\x00<", b"<\x00\x00\x00")):
        return None
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    if head.startswith(b"<\x00"):
        return "utf-16-le"
    if head.startswith(b"\x00<"):
        return "utf-16-be"
    return "utf-8-sig"


def _declares_dtd(member: IO[bytes]) -> bool:
    """Whether the prolog (whatever precedes the root element: the declaration, processing instructions, comments,
    whitespace) holds a document type declaration, in the part's own encoding and however far into the part it is.

    Stops at the root element. Anything that is not a prolog is left for the XML parser to refuse.
    """
    head = member.read(4)
    encoding = _xml_encoding(head)
    if encoding is None:
        return True
    decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
    text = decoder.decode(head)
    at_end = not head

    def more() -> bool:
        nonlocal text, at_end
        if at_end:
            return False
        chunk = member.read(_XML_CHUNK_BYTES)
        at_end = not chunk
        text += decoder.decode(chunk, final=at_end)
        return True

    while True:
        text = text.lstrip()
        if len(text) < 4 and more():
            continue
        if text.startswith("<!--"):
            terminator, start = "-->", 4
        elif text.startswith("<?"):
            terminator, start = "?>", 2
        else:
            return text.startswith("<!")
        end = text.find(terminator, start)
        while end < 0:
            searched = max(start, len(text) - len(terminator))
            if not more():
                return False
            end = text.find(terminator, searched)
        text = text[end + len(terminator):]


def _check_pictures(archive: zipfile.ZipFile, caps: PresentationCaps) -> None:
    """Refuse a deck with a picture whose declared size would take more memory to decode than a chat deck may use.
    Pillow reads only the header here."""
    from PIL import Image

    for info in archive.infolist():
        # Any part can be a picture python-pptx decodes, wherever it lives: only XML is skipped.
        if info.is_dir() or info.filename.endswith((".xml", ".rels")):
            continue
        try:
            with archive.open(info) as member, Image.open(member) as image:
                width, height = image.size
        except Image.DecompressionBombError as exc:
            raise PresentationRefused("too_heavy") from exc
        except MemoryError:
            raise
        except Exception as exc:
            if _allocation_refused(exc):
                raise MemoryError("the deck needed more than its memory limit") from exc
            continue
        if width * height > caps.max_image_pixels:
            raise PresentationRefused("too_heavy")


def _allocation_refused(exc: BaseException) -> bool:
    """Whether *exc* is an allocation the memory limit refused, reported as something other than ``MemoryError``: an
    import's ``OSError`` (ENOMEM), or an inflate that could not get its window. Either is the deck being too large, not
    damaged, and the worker it ran in is retired like any other that hit its limit."""
    if isinstance(exc, OSError):
        return exc.errno == errno.ENOMEM
    return isinstance(exc, zlib.error) and str(exc).startswith(_ZLIB_OUT_OF_MEMORY)


@contextlib.contextmanager
def _memory_limited(limit_bytes: int) -> Iterator[Callable[[], bool]]:
    """Let this worker's data segment grow by at most *limit_bytes* while the deck is read (Linux). Past it an
    allocation raises ``MemoryError`` in this job, rather than the kernel picking a process to kill.

    Yields a check of whether the read came near the limit. libxml2 reports an allocation it was refused as a syntax
    error, so python-pptx fails with ``XMLSyntaxError``: an error that close to the limit is the limit (as in the
    workbook load).
    """
    from app.modules.parsers.excel.workbook_model import (
        _NEAR_LIMIT,
        _enforce_growth_limit,
        _GrowthWatcher,
    )

    with _GrowthWatcher() as growth:
        restore, cap = _enforce_growth_limit(limit_bytes)
        try:
            yield lambda: cap is not None and growth.peak_growth_kb() * 1024 >= limit_bytes * _NEAR_LIMIT
        finally:
            if restore is not None:
                restore()


# -- reading the slides ---------------------------------------------------------------------------------------------


class _Builder:
    """Appends blocks and table groups in reading order, and spends the picture budget."""

    def __init__(self, caps: PresentationCaps) -> None:
        from app.models.blocks import (
            Block,
            BlockGroup,
            BlockType,
            CitationMetadata,
            DataFormat,
            GroupType,
        )

        self._caps = caps
        self._types = (Block, BlockGroup, BlockType, CitationMetadata, DataFormat, GroupType)
        self.blocks: list[Any] = []
        self.groups: list[Any] = []
        self.pictures_kept = 0
        self._picture_bytes = 0

    def text(self, slide: int, text: str) -> None:
        text = text.strip()
        if not text:
            return
        block, _, block_type, citation, data_format, _ = self._types
        self.blocks.append(block(
            index=len(self.blocks), type=block_type.TEXT, format=data_format.TXT, data=text,
            citation_metadata=citation(page_number=slide),
        ))

    def table(self, slide: int, rows: list[list[str]], *, header_row: bool = True) -> None:
        rows = [row for row in rows if any(cell.strip() for cell in row)]
        if not rows:
            return
        block, group, block_type, citation, data_format, group_type = self._types
        from app.models.blocks import BlockGroupChildren

        headers = _headers(rows[0]) if header_row and len(rows) > 1 else None
        body = rows[1:] if headers is not None else rows
        headers = headers or [f"Column_{i + 1}" for i in range(max(len(row) for row in rows))]
        start = len(self.blocks)
        group_index = len(self.groups)
        for number, row in enumerate(body, start=1):
            pairs = [f"{headers[i] if i < len(headers) else f'Column_{i + 1}'}: {cell.strip()}"
                     for i, cell in enumerate(row) if cell.strip()]
            self.blocks.append(block(
                index=len(self.blocks), type=block_type.TABLE_ROW, format=data_format.JSON,
                data={"row_natural_language_text": ", ".join(pairs), "row_number": number},
                parent_index=group_index, citation_metadata=citation(page_number=slide),
            ))
        self.groups.append(group(
            index=group_index, type=group_type.TABLE, format=data_format.JSON,
            data={"table_summary": "", "column_headers": headers},
            children=BlockGroupChildren.from_indices(block_indices=list(range(start, len(self.blocks)))),
            citation_metadata=citation(page_number=slide),
        ))

    def picture(self, slide: int, blob: bytes, content_type: str) -> None:
        uri = None
        if self.pictures_kept < self._caps.max_pictures:
            uri = self._picture_uri(blob, content_type)
        if uri is None or self._picture_bytes + len(uri) > self._caps.max_picture_bytes:
            self.text(slide, f"[picture on slide {slide}]")
            return
        block, _, block_type, citation, data_format, _ = self._types
        self.pictures_kept += 1
        self._picture_bytes += len(uri)
        self.blocks.append(block(
            index=len(self.blocks), type=block_type.IMAGE, format=data_format.BASE64, data={"uri": uri},
            citation_metadata=citation(page_number=slide),
        ))

    def _picture_uri(self, blob: bytes, content_type: str) -> str | None:
        from app.utils.image_utils import LLM_IMAGE_MEDIA_TYPES, downscale_to_limits

        media_type = content_type.lower().replace("image/jpg", "image/jpeg")
        if media_type not in LLM_IMAGE_MEDIA_TYPES:  # anything else Pillow can open is sent as PNG
            blob = _as_png(blob)
            if blob is None:
                return None
            media_type = "image/png"
        return downscale_to_limits(
            f"data:{media_type};base64,{base64.b64encode(blob).decode('ascii')}",
            max_long_edge_px=self._caps.picture_long_edge_px,
            max_bytes=self._caps.picture_part_bytes,
        )

    def container(self) -> BlocksContainer:
        from app.models.blocks import BlocksContainer

        return BlocksContainer(blocks=self.blocks, block_groups=self.groups)


def _headers(first_row: list[str]) -> list[str] | None:
    """The first row as column names, or None when it cannot name every column once."""
    names = [cell.strip() for cell in first_row]
    if not all(names) or len(set(names)) != len(names):
        return None
    return names


def _as_png(blob: bytes) -> bytes | None:
    """A raster a model does not take (BMP, TIFF) as PNG; None for anything Pillow cannot decode (EMF, WMF)."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(blob)) as image:
            out = io.BytesIO()
            image.convert("RGBA" if image.mode in ("RGBA", "LA", "P") else "RGB").save(out, "PNG")
            return out.getvalue()
    except MemoryError:
        raise
    except Exception:
        return None


def _position(shape: Any) -> tuple[int, int]:  # noqa: ANN401 - a python-pptx shape
    return (getattr(shape, "top", None) or 0, getattr(shape, "left", None) or 0)


def _shapes_in_order(shapes: Iterable[Any]) -> Iterator[Any]:
    """Top to bottom, then left to right, as a reader scans a slide; a group's shapes in place of the group."""
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    for shape in sorted(shapes, key=_position):
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _shapes_in_order(shape.shapes)
        else:
            yield shape


def _paragraphs(text_frame: Any) -> Iterator[str]:  # noqa: ANN401
    for paragraph in text_frame.paragraphs:
        # ``text`` has fields and line breaks (as a vertical tab), which the runs alone leave out.
        text = paragraph.text.replace("\v", "\n")
        if text.strip():
            yield text


def _table(builder: _Builder, slide: int, table: Any) -> None:  # noqa: ANN401
    rows = [[cell.text for cell in row.cells] for row in table.rows]
    builder.table(slide, rows, header_row=bool(getattr(table, "first_row", True)))


def _chart(builder: _Builder, slide: int, chart: Any) -> None:  # noqa: ANN401
    """A chart's title, then its cached data as a table: categories down, one column per series (for an XY or bubble
    chart, one row per point)."""
    from pptx.chart.series import XySeries

    try:
        if chart.has_title and chart.chart_title.has_text_frame:
            builder.text(slide, f"Chart: {chart.chart_title.text_frame.text}")
    except MemoryError:
        raise
    except Exception:  # a title python-pptx cannot read: the chart's data still follows
        pass
    try:
        plots = list(chart.plots)
        series = [s for plot in plots for s in plot.series]
        categories = [str(c) for c in plots[0].categories] if plots else []
    except MemoryError:
        raise
    except Exception:
        builder.text(slide, f"[chart on slide {slide}]")
        return
    if not series:
        builder.text(slide, f"[chart on slide {slide}]")
        return
    if any(isinstance(s, XySeries) for s in series):
        builder.table(slide, xy_chart_rows(series))
        return
    names = [str(s.name or f"Series {i + 1}") for i, s in enumerate(series)]
    values = [_cached_points(s, "c:val") for s in series]
    count = max(len(categories), *(_point_count(s, "c:val", v) for s, v in zip(series, values, strict=True)))
    if not count:
        builder.text(slide, "Chart series: " + ", ".join(names))
        return
    # Without category labels the values still count: each row is named by its position.
    rows = [["Category" if categories else "Point", *names]]
    for i in range(count):
        label = (categories[i] if i < len(categories) else "") if categories else str(i + 1)
        rows.append([label, *(v.get(i, "") for v in values)])
    builder.table(slide, rows)


def xy_chart_rows(series: list[Any]) -> list[list[str]]:
    """A header, then one row per point: its series, X and Y, and a bubble's size. X values are not categories, so
    python-pptx has no reader for them: they come from the series' cached points."""
    from pptx.chart.series import BubbleSeries

    sized = any(isinstance(s, BubbleSeries) for s in series)
    rows = [["Series", "X", "Y", *(["Size"] if sized else [])]]
    for i, each in enumerate(series):
        name = str(each.name or f"Series {i + 1}")
        xs, ys = _cached_points(each, "c:xVal"), _cached_points(each, "c:yVal")
        sizes = _cached_points(each, "c:bubbleSize") if sized else {}
        rows.extend(
            [name, xs.get(index, ""), ys.get(index, ""), *([sizes.get(index, "")] if sized else [])]
            for index in range(_point_count(each, "c:yVal", ys))
        )
    return rows


def _cached_points(series: Any, tag: str) -> dict[int, str]:  # noqa: ANN401 - a python-pptx series
    """The series' cached values under *tag*, by point index, in one pass. python-pptx's own reader searches the
    cache again for every point, which is quadratic in the points. A blank cell has no point and stays blank."""
    points: dict[int, str] = {}
    for point in series._element.xpath(f"./{tag}//c:pt"):
        values = point.xpath("./c:v")
        if values and values[0].text is not None:
            text = values[0].text
            with contextlib.suppress(ValueError):
                text = _number(float(text))
            points[int(point.get("idx", len(points)))] = text
    return points


def _point_count(series: Any, tag: str, points: dict[int, str]) -> int:  # noqa: ANN401 - a python-pptx series
    declared = series._element.xpath(f"./{tag}//c:ptCount/@val")
    counted = max(points, default=-1) + 1
    try:
        return max(int(declared[0]), counted) if declared else counted
    except ValueError:
        return counted


def _number(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _smartart(builder: _Builder, slide_part: Any, shape: Any, slide: int) -> bool:  # noqa: ANN401
    """The text of a SmartArt diagram, from its data part. False when *shape* is not one."""
    from lxml import etree

    graphic_data = shape._element.find(f".//{{{_DRAWING_NS}}}graphicData")
    if graphic_data is None or graphic_data.get("uri") != _DIAGRAM_URI:
        return False
    rel_ids = graphic_data.find(f"{{{_DIAGRAM_URI}}}relIds")
    rel_id = rel_ids.get(f"{{{_REL_NS}}}dm") if rel_ids is not None else None
    if not rel_id:
        return True
    try:
        blob = slide_part.related_part(rel_id).blob
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        root = etree.fromstring(blob, parser)
    except MemoryError:
        raise
    except Exception:
        builder.text(slide, f"[diagram on slide {slide}]")
        return True
    for point in root.iter(f"{{{_DIAGRAM_URI}}}pt"):
        text_body = point.find(f"{{{_DIAGRAM_URI}}}t")
        if text_body is None:
            continue
        for paragraph in text_body.iter(f"{{{_DRAWING_NS}}}p"):
            builder.text(slide, "".join(t.text or "" for t in paragraph.iter(f"{{{_DRAWING_NS}}}t")))
    return True


def _picture(builder: _Builder, shape: Any, slide: int) -> bool:  # noqa: ANN401
    """Add *shape*'s picture. False when it has none."""
    try:
        image = shape.image
    except (AttributeError, KeyError, ValueError):
        return False  # not a picture, or a linked one whose bytes are not in the deck
    builder.picture(slide, image.blob, image.content_type or "")
    return True


def _slide(builder: _Builder, slide: Any, number: int) -> None:  # noqa: ANN401
    title_shape = slide.shapes.title
    title = title_shape.text_frame.text.strip() if title_shape is not None and title_shape.has_text_frame else ""
    hidden = slide._element.get("show") in ("0", "false")
    label = f"Slide {number}" + (" (hidden)" if hidden else "")
    builder.text(number, f"{label}: {title}" if title else label)
    for shape in _shapes_in_order(slide.shapes):
        if title_shape is not None and shape.shape_id == title_shape.shape_id:
            continue
        if getattr(shape, "has_table", False) and shape.has_table:
            _table(builder, number, shape.table)
        elif getattr(shape, "has_chart", False) and shape.has_chart:
            _chart(builder, number, shape.chart)
        elif _smartart(builder, slide.part, shape, number) or _picture(builder, shape, number):
            continue
        elif shape.has_text_frame:
            for text in _paragraphs(shape.text_frame):
                builder.text(number, text)
    if slide.has_notes_slide:
        notes = slide.notes_slide.notes_text_frame
        text = notes.text.strip() if notes is not None else ""
        if text:
            builder.text(number, f"{SPEAKER_NOTES_PREFIX}{text}")


def presentation_to_blocks(content: bytes, caps: PresentationCaps) -> BlocksContainer:
    """Read a .pptx into blocks for a chat message: one "Slide N: title" block where each slide starts, its text,
    tables, charts (as tables) and pictures in reading order, then "Speaker notes: ..." for its notes.

    Pictures past ``caps.max_pictures`` or ``caps.max_picture_bytes`` become "[picture on slide N]". Raises
    :class:`PresentationRefused`; a deck that needs more memory than ``caps.memory_limit_bytes`` raises
    ``MemoryError`` (Linux), and the pool retires the worker either way it ends.
    """
    from PIL import Image

    package_facts(content, caps)
    pixel_limit, Image.MAX_IMAGE_PIXELS = Image.MAX_IMAGE_PIXELS, caps.max_image_pixels
    try:
        return _read(content, caps)
    finally:
        Image.MAX_IMAGE_PIXELS = pixel_limit


def _read(content: bytes, caps: PresentationCaps) -> BlocksContainer:
    # Imported before the limit: on a cold worker the imports would count against the deck, and an allocation
    # refused during an import surfaces as OSError (ENOMEM), not MemoryError.
    for module in _READER_MODULES:
        importlib.import_module(module)
    import pptx

    with _memory_limited(caps.memory_limit_bytes) as near_limit:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            _check_xml_parts(archive)
            _check_pictures(archive, caps)
        builder = _Builder(caps)
        try:
            slides = list(pptx.Presentation(io.BytesIO(content)).slides)
            if len(slides) > caps.max_slides:
                raise PresentationRefused("too_many_slides", len(slides))
            for number, slide in enumerate(slides, start=1):
                _slide(builder, slide, number)
        except (PresentationRefused, MemoryError):
            raise
        except Exception as exc:  # a part python-pptx cannot read: a missing relationship, bad XML, a bad zip member
            if _allocation_refused(exc) or near_limit():
                raise MemoryError("the deck needed more than its memory limit") from exc
            raise PresentationRefused("malformed", cause=type(exc).__name__) from exc
        return builder.container()
