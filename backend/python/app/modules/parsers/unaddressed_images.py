"""The note for a document whose images were left out because it does not give their web address.

An image is fetched only from an ``http(s)://`` address. A relative path (``images/a.png``) or an address only another
program can resolve (``cid:``, ``file:``) names no such place, so the image is skipped and the text is indexed without it.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

# ``data:`` images need no address. The placeholder stands for a Markdown reference with no definition, which is plain
# text and not an image (``image_references.extract_and_replace_images``).
_NOT_A_MISSING_ADDRESS = ("http://", "https://", "data:", "[unknown reference:")

# The run stops at "<" as well as ">", so tags that are never closed do not each read the rest of the text (quadratic, in
# one call that holds the GIL). No labelled tag is missed: ``extract_and_replace_images`` writes "<" in a value as "&lt;".
_HTML_IMAGE_LABEL = re.compile(r'<img\b[^<>]*\balt="(Image_\d+)"', re.IGNORECASE)


def lacks_web_address(url: str) -> bool:
    """Whether *url* refers to an image without saying where on the web it is."""
    address = url.strip().lower()
    return bool(address) and not address.startswith(_NOT_A_MISSING_ADDRESS)


def _drawn_images(markdown: str) -> set[str]:
    """The labels in *markdown* a reader sees as images: not a code sample's, in a table cell or a list as anywhere else."""
    from markdown_it import MarkdownIt  # noqa: PLC0415

    from app.modules.parsers.markdown.inline_html import with_linear_inline_html

    drawn: set[str] = set()
    for block in with_linear_inline_html(MarkdownIt("commonmark").enable("table")).parse(markdown):
        for token in (block, *(block.children or ())):
            if token.type == "image":
                drawn.add(token.content)
            elif token.type in ("html_block", "html_inline"):
                drawn.update(_HTML_IMAGE_LABEL.findall(token.content))
    return drawn


def unaddressed_images_note(
    images: Sequence[Mapping[str, str]], uris: Sequence[str | None], markdown: str | None = None,
) -> str | None:
    """The note to put on the record, or None when no image was left out for want of a web address.

    ``uris`` is what ``ImageParser.urls_to_base64`` returned for ``images``. For Markdown pass ``markdown``, the text with
    the images' labels in it: its images are found before it is parsed, so image syntax in a code sample is among them.
    It is parsed again only when an image may be missing; from a coroutine, call this through ``offload_if_large``.
    """
    from app.utils.user_errors import images_without_address_note  # noqa: PLC0415

    missing = {
        image["new_alt_text"] for image, uri in zip(images, uris, strict=False)
        if not uri and lacks_web_address(image["url"])
    }
    if missing and markdown is not None:
        missing &= _drawn_images(markdown)
    return images_without_address_note() if missing else None


def unaddressed_images_metadata(
    images: Sequence[Mapping[str, str]], uris: Sequence[str | None], markdown: str | None = None,
) -> dict[str, str]:
    """``unaddressed_images_note`` as the parse metadata the indexing service writes on the record; empty without one."""
    from app.services.parsing.text_fallback import INDEXING_NOTE_KEY  # noqa: PLC0415

    note = unaddressed_images_note(images, uris, markdown)
    return {INDEXING_NOTE_KEY: note} if note else {}
