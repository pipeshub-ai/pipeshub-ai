"""Selectolax-backed HTML parser.

Converts HTML directly to ``BlocksContainer`` by walking the DOM with
Selectolax (Lexbor).  No ML models, no Docling pipeline — just a fast
structural parse.

For the Docling-backed parser (richer layout analysis, bounding boxes, file
parsing), use :class:`DoclingHtmlParser` (or the ``HTMLParser`` alias in
``html_parser.py``) instead.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Tuple

from app.modules.parsers.image_parser.image_parser import ImageParser
from app.modules.parsers.html_parser.image_sources import img_source
from app.modules.parsers.markdown.image_references import is_inline_raster_image
from app.services.parsing.interface import ParseResult
from bs4 import BeautifulSoup

from app.models.blocks import BlocksContainer
from app.modules.parsers.html_parser.html_to_blocks import (
    ORIGINAL_ALT_ATTR,
    HtmlToBlocksConverter,
)
from app.modules.parsers.html_parser.url_utils import replace_relative_image_urls
from app.modules.parsers.text_decoding import decode_text
from app.modules.parsers.unaddressed_images import unaddressed_images_metadata
from app.utils.error_class import error_text


class SelectolaxHtmlParser:
    """HTML parser backed by Selectolax (Lexbor).

    Responsibilities
    ----------------
    * ``parse_to_blocks`` – convert an HTML string directly to a
      ``BlocksContainer`` without involving Docling.  Accepts optional
      ``base_url`` and ``caption_map`` so relative image ``src`` values and
      alt-text keys can be resolved before block emission.
    * ``replace_relative_image_urls`` – shared pre-processing step (same
      logic as :class:`DoclingHtmlParser`) that absolutizes relative image URLs
      using ``<base>``, canonical link, or other heuristics in the document.
    """

    # ``clean_html`` and ``replace_relative_image_urls`` are pure functions of their text
    # argument, so a caller may run them on a worker thread. A backend without this flag
    # (Docling) keeps its callers' passes on the event loop, as before.
    PASSES_MAY_RUN_OFF_LOOP = True

    def __init__(self, *, allow_remote_fetch: bool = True, **kwargs: object) -> None:
        self._converter = HtmlToBlocksConverter()
        self._logger = kwargs.get("logger") or logging.getLogger(__name__)
        # False for a mail's HTML: fetching its remote images would tell the sender it was read.
        self._allow_remote_fetch = allow_remote_fetch

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    

    async def parse(
        self,
        content: bytes,
        record_name: str,
        config: dict[str, Any] | None = None,
    ) -> ParseResult:
        html_content = decode_text(content, html=True)

        html_content = html_content.strip()

        # BeautifulSoup cleaning + image-tag extraction is synchronous CPU
        # work; run it off the event loop.
        modified_html, images = await asyncio.to_thread(
            self._prepare_html, html_content
        )

        # Extract image URLs and convert to base64 (mirrors the Markdown flow)
        caption_map: Dict[str, str] = {}
        images_note: dict[str, str] = {}

        if images:

            urls_to_convert = [image["url"] for image in images]
            base64_urls = await ImageParser.urls_to_base64(
                urls_to_convert,
                allow_remote_fetch=self._allow_remote_fetch and (config or {}).get("allow_remote_fetch", True),
            )

            for i, image in enumerate(images):
                if base64_urls[i]:
                    caption_map[image["new_alt_text"]] = base64_urls[i]
            # Where remote images are not fetched at all, a full address would not have helped.
            if self._allow_remote_fetch:
                images_note = unaddressed_images_metadata(images, base64_urls)

        block_containers = await self.parse_to_blocks(
            modified_html,
            caption_map=caption_map if caption_map else None,
        )
        return ParseResult(
            block_container=block_containers,
            metadata={"record_name": record_name, **images_note},
        )

    def _prepare_html(self, html_content: str) -> Tuple[str, List[Dict[str, str]]]:
        """Sync CPU-bound HTML pre-processing (clean + absolutize + extract
        image tags). Called via ``asyncio.to_thread`` from :meth:`parse`.
        """
        cleaned = self.clean_html(html_content)
        cleaned = self.replace_relative_image_urls(cleaned)
        return self.extract_and_replace_images(cleaned)

    async def parse_to_blocks(
        self,
        html_content: str,
        caption_map: Dict[str, str] | None = None,
        base_url: str | None = None,
        name: str | None = None,
    ) -> BlocksContainer:
        """Convert HTML directly to a ``BlocksContainer``.

        Args:
            html_content: HTML source string.
            caption_map: Optional mapping of image alt-text labels to
                base-64 data URIs (or any string value).  When provided,
                matching image blocks will have their ``data["uri"]`` set.
            base_url: Optional base URL for resolving relative image ``src``
                attributes when no ``<base>`` tag is present.
            name: Unused; kept for signature compatibility with other HTML backends.

        Returns:
            Populated ``BlocksContainer``.
        """
        return await asyncio.to_thread(
            self._converter.convert,
            html_content,
            base_url=base_url,
            caption_map=caption_map,
        )

    def clean_html(self, html_content: str) -> str:
        """Remove non-content elements from HTML.

        Strips script, style, noscript, iframe, nav, footer, and header elements.

        Args:
            html_content: Raw HTML source.

        Returns:
            Cleaned HTML string.
        """
        try:
            soup = BeautifulSoup(html_content, "html.parser")
            for element in soup(
                ["script", "style", "noscript", "iframe", "nav", "footer", "header"]
            ):
                element.decompose()
            return str(soup)
        except Exception as e:
            self._logger.warning("Failed to clean HTML: %s", error_text(e))
            return html_content

    def extract_and_replace_images(
        self, html_content: str
    ) -> Tuple[str, List[Dict[str, str]]]:
        """Extract image URLs and replace alt-text with sequential ``Image_N`` labels.

        Analogous to the Markdown parser's ``extract_and_replace_images``.
        Call before ``parse`` / ``parse_to_blocks`` to collect image URLs for
        base-64 conversion; the returned label list lets you build a
        ``caption_map`` keyed by ``new_alt_text``.

        Args:
            html_content: HTML source string (should already have relative URLs
                absolutized via ``replace_relative_image_urls``).

        Returns:
            A 2-tuple of:
            - Modified HTML with ``alt`` attributes rewritten to ``Image_N``
              and the author's alt kept in ``data-ph-alt``.
            - List of dicts describing each image::

                {
                    "url": "<original src>",
                    "alt_text": "<original alt>",
                    "new_alt_text": "Image_N",
                }
        """
        soup = BeautifulSoup(html_content, "html.parser")
        images: List[Dict[str, str]] = []
        image_counter = 1

        for img_tag in soup.find_all("img"):
            src = img_source(img_tag)
            if not src:
                continue
            # A raster data: image already is the image; the converter stores it
            # as it is. Anything else, an SVG or another data: URI, is reported
            # for the caller to rasterise or refuse.
            if is_inline_raster_image(src):
                continue

            original_alt = img_tag.get("alt", "").strip()
            new_alt = f"Image_{image_counter}"
            img_tag["alt"] = new_alt
            # The key replaces the only description the image has; the
            # converter reads it back as the image's alt text and caption.
            img_tag[ORIGINAL_ALT_ATTR] = original_alt
            images.append({
                "url": src,
                "alt_text": original_alt,
                "new_alt_text": new_alt,
            })
            image_counter += 1

        return str(soup), images

    def replace_relative_image_urls(self, html_content: str) -> str:
        """Replace relative image URLs with absolute URLs in the HTML string.

        Identical behaviour to :meth:`DoclingHtmlParser.replace_relative_image_urls`.
        Call this before ``parse_to_blocks`` when image blocks should carry
        fully qualified URLs.

        Args:
            html_content: Raw HTML source.

        Returns:
            HTML with relative ``img`` ``src`` values rewritten when a base
            URL can be inferred from the document.
        """
        return replace_relative_image_urls(html_content)
