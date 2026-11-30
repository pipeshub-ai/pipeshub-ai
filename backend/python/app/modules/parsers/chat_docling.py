"""A Word document attached to a chat message, read by Docling inside a parse worker.

Runs in a worker of its own pool (``parse_pool.submit_dedicated``), never in the query service: Docling imports torch
(10 to 20 s cold, about a gigabyte resident) and holds the GIL while it converts, which in the service stalled the
event loop for everyone. It is the same Docling converter indexing uses, and the blocks converter with table
enrichment off: enrichment is an LLM call per table, which an upload must not wait on or pay for.

Returns the capped blocks rather than the Docling document: validating a large document back in the service was
itself a stall of most of a second.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import io
import logging
import zipfile
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.modules.parsers.pptx.chat_presentation import (
    _MAX_DIRECTORY_BYTES,
    _directory_size,
    _memory_limited,
)
from app.modules.parsers.pptx.chat_presentation import (
    PresentationRefused as DocumentRefused,
)

if TYPE_CHECKING:
    from app.models.blocks import BlocksContainer

__all__ = ["DocumentCaps", "DocumentRefused", "docx_to_blocks", "package_check"]

_MAIN_PART = "word/document.xml"


@dataclass(frozen=True)
class DocumentCaps:
    max_entries: int
    max_uncompressed_bytes: int
    max_pictures: int
    max_picture_bytes: int
    memory_limit_bytes: int


def package_check(content: bytes, caps: DocumentCaps) -> None:
    """Refuse what will never be read, from the zip's central directory alone (cheap enough for the event loop)."""
    directory_size = _directory_size(content)  # the deck's bound: ZIP64 counts as over it
    if not content.startswith(b"PK\x03\x04") or directory_size is None:
        raise DocumentRefused("not_document")
    if directory_size > _MAX_DIRECTORY_BYTES:
        raise DocumentRefused("too_complex")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, ValueError, OSError, EOFError, NotImplementedError) as exc:  # NotImplemented: a version
        raise DocumentRefused("malformed") from exc
    if len(infos) > caps.max_entries or sum(info.file_size for info in infos) > caps.max_uncompressed_bytes:
        raise DocumentRefused("too_complex")
    if any(info.flag_bits & 0x1 for info in infos):
        raise DocumentRefused("encrypted")
    if _MAIN_PART not in {info.filename for info in infos}:
        raise DocumentRefused("not_document")


def _cap_pictures(container: BlocksContainer, caps: DocumentCaps) -> None:
    """Keep the first pictures up to the caps; the rest keep their place as text."""
    from app.models.blocks import BlockType, DataFormat

    kept = spent = 0
    for block in container.blocks:
        if block.type != BlockType.IMAGE:
            continue
        uri = block.data.get("uri") if isinstance(block.data, dict) else None
        if isinstance(uri, str) and kept < caps.max_pictures and spent + len(uri) <= caps.max_picture_bytes:
            kept += 1
            spent += len(uri)
            continue
        page = block.citation_metadata.page_number if block.citation_metadata else None
        block.type, block.format = BlockType.TEXT, DataFormat.TXT
        block.data = f"[picture on page {page}]" if page else "[picture]"


def docx_to_blocks(content: bytes, caps: DocumentCaps) -> BlocksContainer:
    """Read a .docx into blocks for a chat message. Raises :class:`DocumentRefused`; past
    ``caps.memory_limit_bytes`` of growth (Linux) ``MemoryError``, after which the pool retires the worker."""
    package_check(content, caps)
    # Imported, and the converter built, before the limit: on a cold worker Docling's imports (torch among them, about
    # a gigabyte) would be charged to the document, and an import refused memory raises OSError, not MemoryError.
    from docling.datamodel.base_models import DocumentStream

    from app.modules.parsers.pdf.docling_processor import _get_converter
    from app.utils.converters.docling_doc_to_blocks import (
        DoclingDocToBlocksConverter,
    )

    converter = _get_converter()
    # 0 in a thread of the service (no workers): the limit would apply to the whole service.
    limited = _memory_limited(caps.memory_limit_bytes) if caps.memory_limit_bytes else contextlib.nullcontext(_never)
    with limited as near_limit:
        try:
            result = converter.convert(DocumentStream(name="attachment.docx", stream=io.BytesIO(content)))
        except MemoryError:
            raise
        except Exception as exc:
            if (isinstance(exc, OSError) and exc.errno == errno.ENOMEM) or near_limit():
                raise MemoryError("the document needed more than its memory limit") from exc
            raise DocumentRefused("malformed", cause=type(exc).__name__) from exc
        if result.status.value != "success":
            raise DocumentRefused("malformed", cause=str(result.status.value))
        blocks = DoclingDocToBlocksConverter(logger=logging.getLogger(__name__), config=None)
        container = asyncio.run(blocks.convert(result.document, skip_table_enrichment=True))
        _cap_pictures(container, caps)
        return container


def _never() -> bool:
    return False
