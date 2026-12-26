"""The note for a document whose images were left out because it does not give their web address.

An image is fetched only from an ``http(s)://`` address. A relative path (``images/a.png``) or an address only another
program can resolve (``cid:``, ``file:``) names no such place, so the image is skipped and the text is indexed without it.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.models.blocks import BlocksContainer

# ``data:`` images need no address. The placeholder stands for a Markdown reference with no definition, which is plain
# text and not an image (``image_references.extract_and_replace_images``).
_NOT_A_MISSING_ADDRESS = ("http://", "https://", "data:", "[unknown reference:")

# An image's label still inside its own markup. The second form also matches in JSON, where the quote is escaped.
_LABEL_IN_MARKUP = re.compile(r'!\[(Image_\d+)\]|\balt=\\?"(Image_\d+)\\?"')


def lacks_web_address(url: str) -> bool:
    """Whether *url* refers to an image without saying where on the web it is."""
    address = url.strip().lower()
    return bool(address) and not address.startswith(_NOT_A_MISSING_ADDRESS)


def unaddressed_images_note(
    images: Sequence[Mapping[str, str]], uris: Sequence[str | None], parsed: BlocksContainer | str | None = None,
) -> str | None:
    """The note to put on the record, or None when no image was left out for want of a web address.

    ``uris`` is what ``ImageParser.urls_to_base64`` returned for ``images``. For Markdown pass ``parsed``, the blocks or
    the serialised document: its images are found before it is parsed, so image syntax in a code sample is among them.
    A sample keeps its markup in the parsed text, while a real image leaves none, which tells the two apart.
    """
    from app.utils.user_errors import images_without_address_note

    missing = {
        image["new_alt_text"] for image, uri in zip(images, uris, strict=False)
        if not uri and lacks_web_address(image["url"])
    }
    if missing and parsed is not None:
        texts = [parsed] if isinstance(parsed, str) else [b.data for b in parsed.blocks if isinstance(b.data, str)]
        for text in texts:
            missing.difference_update(m.group(1) or m.group(2) for m in _LABEL_IN_MARKUP.finditer(text))
    return images_without_address_note() if missing else None


def unaddressed_images_metadata(
    images: Sequence[Mapping[str, str]], uris: Sequence[str | None], parsed: BlocksContainer | str | None = None,
) -> dict[str, str]:
    """``unaddressed_images_note`` as the parse metadata the indexing service writes on the record; empty without one."""
    from app.services.parsing.text_fallback import INDEXING_NOTE_KEY

    note = unaddressed_images_note(images, uris, parsed)
    return {INDEXING_NOTE_KEY: note} if note else {}
