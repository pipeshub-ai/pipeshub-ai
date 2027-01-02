"""The note for a Word file with pictures Docling found but could not read.

Docling keeps such a picture (an unsupported or damaged image) without its image, and a picture block without an image is
left out of the index. Only Word files are noted: a deck's charts reach the blocks the same way, and their text is indexed
beside them (``pptx/chart_smartart.py``). A Word file's native chart is a picture without an image as well, and is not
damaged, so it is not noted.
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from app.models.blocks import BlockType
from app.utils.image_utils import is_damaged_image
from app.utils.user_errors import unread_pictures_note

if TYPE_CHECKING:
    from docling_core.types.doc.document import DoclingDocument

    from app.models.blocks import BlocksContainer


def note_for_unread_pictures(container: BlocksContainer, doc: DoclingDocument) -> str | None:
    """The note to put on a Word file's record, or None when every picture block but the charts has its image."""
    # Docling's Word reader classifies only native charts, and keeps their numbers in ``tabular_chart``.
    charts = {p.self_ref for p in doc.pictures if p.meta and (p.meta.classification or p.meta.tabular_chart)}
    for block in container.blocks:
        if (block.type == BlockType.IMAGE and block.source_id not in charts
                and not (isinstance(block.data, dict) and block.data.get("uri"))):
            return unread_pictures_note()
    return None


async def damaged_pictures_note(container: BlocksContainer | None) -> str | None:
    """The note to put on the record, or None when every inline picture of *container* decodes.

    For the readers that hand over a picture's data as it came (HTML, Markdown, a connector's blocks, a picture file): a
    damaged one is found only by decoding it.
    """
    if container is None:
        return None
    uris = [
        block.data["uri"] for block in container.blocks
        if block.type == BlockType.IMAGE and isinstance(block.data, dict)
        and isinstance(block.data.get("uri"), str) and block.data["uri"].startswith("data:")
    ]
    # One thread for all of them, one picture decoded at a time; the first damaged one settles it.
    if uris and await asyncio.to_thread(lambda: any(is_damaged_image(uri) for uri in uris)):
        return unread_pictures_note()
    return None


def unread_pictures_metadata(doc: DoclingDocument, container: BlocksContainer) -> dict[str, str]:
    """``note_for_unread_pictures`` as parse metadata when Docling read ``doc`` as a Word file, for a path that builds blocks
    without knowing the record's type; empty without a note."""
    from app.services.parsing.text_fallback import INDEXING_NOTE_KEY

    mimetype = getattr(getattr(doc, "origin", None), "mimetype", None) or ""
    note = note_for_unread_pictures(container, doc) if "wordprocessingml" in mimetype else None
    return {INDEXING_NOTE_KEY: note} if note else {}
