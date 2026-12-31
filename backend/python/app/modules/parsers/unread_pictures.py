"""The note for a Word file with pictures or charts Docling found but could not read.

Docling keeps such a picture (an unsupported or damaged image) without its image, and a picture block without an image is
left out of the index. Only Word files are noted: a deck's charts reach the blocks the same way, and their text is indexed
beside them (``pptx/chart_smartart.py``). A Word file's native chart is a picture without an image as well: the blocks
converter indexes its values as text beside it, and it is noted only when there were no values to index (or none that one
table can state: an XY chart whose series have different X values, ``word_charts.py``).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.models.blocks import BlockType
from app.utils.user_errors import unread_pictures_note

if TYPE_CHECKING:
    from docling_core.types.doc.document import DoclingDocument

    from app.models.blocks import BlocksContainer


def note_for_unread_pictures(container: BlocksContainer) -> str | None:
    """The note to put on a Word file's record, or None when every picture block has its image or its chart's text."""
    # A chart's text blocks carry the ref of its picture.
    with_text = {block.source_id for block in container.blocks if block.type == BlockType.TEXT}
    for block in container.blocks:
        if (block.type == BlockType.IMAGE and block.source_id not in with_text
                and not (isinstance(block.data, dict) and block.data.get("uri"))):
            return unread_pictures_note()
    return None


def unread_pictures_metadata(doc: DoclingDocument, container: BlocksContainer) -> dict[str, str]:
    """``note_for_unread_pictures`` as parse metadata when Docling read ``doc`` as a Word file, for a path that builds blocks
    without knowing the record's type; empty without a note."""
    from app.services.parsing.text_fallback import INDEXING_NOTE_KEY

    mimetype = getattr(getattr(doc, "origin", None), "mimetype", None) or ""
    note = note_for_unread_pictures(container) if "wordprocessingml" in mimetype else None
    return {INDEXING_NOTE_KEY: note} if note else {}
