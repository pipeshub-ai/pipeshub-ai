"""Docling-backed HTML parser.

Feeds HTML into Docling's ``DocumentConverter``.  Use this parser when you need
Docling's layout-analysis output (bounding boxes, page numbers, richer table
detection) for HTML content stored as a file or routed through the Docling
pipeline.

For a faster, purely structural parse that produces ``BlocksContainer`` directly
without ML overhead, use :class:`SelectolaxHtmlParser` instead.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Tuple

from app.modules.parsers.image_parser.image_parser import ImageParser
from app.modules.parsers.markdown.image_references import is_inline_raster_image
from app.services.parsing.interface import ParseResult
from bs4 import BeautifulSoup
from docling_core.types.doc.document import DoclingDocument

from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.utils.lazy_heavy import require_off_loop
from app.models.blocks import BlocksContainer
from app.modules.parsers.html_parser import url_utils
from app.modules.parsers.text_decoding import decode_text
from app.modules.parsers.unaddressed_images import unaddressed_images_metadata
from app.utils.converters.caption_map import apply_caption_map
from app.utils.error_class import error_text


if TYPE_CHECKING:
    from docling.document_converter import DocumentConverter


class DoclingHtmlParser:
    """HTML parser backed by Docling.

    Responsibilities
    ----------------
    * ``parse_string`` – encode HTML content as UTF-8 bytes for Docling ingestion.
    * ``parse_file`` – parse an HTML file on disk via Docling's
      ``DocumentConverter`` and return a ``DoclingDocument``.
    * ``replace_relative_image_urls`` – pre-process image references so relative
      ``src`` values are absolutized using ``<base>``, canonical link, or other
      heuristics.  Shared by this parser and :class:`SelectolaxHtmlParser`.
    """

    def __init__(
        self,
        logger: logging.Logger | None = None,
        config_service: object | None = None,
        *,
        allow_remote_fetch: bool = True,
    ) -> None:
        self._converter: "DocumentConverter | None" = None
        self._logger = logger or logging.getLogger(__name__)
        self._config_service = config_service
        # False for a mail's HTML: fetching its remote images would tell the sender it was read.
        self._allow_remote_fetch = allow_remote_fetch

    @property
    def converter(self) -> "DocumentConverter":
        """The Docling converter, built on first use (this imports ``docling``; see
        ``app.utils.lazy_heavy``). Call from a worker thread or after ``ensure_docling()``."""
        if self._converter is None:
            require_off_loop()
            from docling.datamodel.base_models import InputFormat
            from docling.document_converter import DocumentConverter

            self._converter = DocumentConverter(allowed_formats=[InputFormat.HTML])
        return self._converter

    @converter.setter
    def converter(self, value: "DocumentConverter") -> None:
        self._converter = value

    def parse_string(self, html_content: str) -> bytes:
        """
        Parse HTML content from a string.

        Args:
            html_content (str): HTML content as a string

        Returns:
            Document: Parsed Docling document

        Raises:
            ValueError: If parsing fails
        """
        # Convert string to bytes
        html_bytes = html_content.encode("utf-8")
        return html_bytes


    def parse_file(self, file_path: str) -> DoclingDocument:
        """
        Parse HTML content from a file.

        Args:
            file_path (str): Path to the HTML file

        Returns:
            Document: Parsed Docling document

        Raises:
            ValueError: If parsing fails
        """
        result = self.converter.convert(file_path)

        if result.status.value != "success":
            raise DocumentProcessingError(
                f"Failed to parse HTML: {result.status}",
                details={"status": str(result.status)},
            )

        return result.document

    def get_base_url_from_html(self, soup: BeautifulSoup) -> str | None:
        """
        Extract base URL from HTML document using multiple fallback strategies.

        Args:
            soup: BeautifulSoup object

        Returns:
            Base URL as string, or None if not found
        """
        return url_utils.get_base_url_from_html(soup)

    def extract_and_replace_images(
        self, html_content: str
    ) -> Tuple[str, List[Dict[str, str]]]:
        """Extract image URLs and replace alt-text with sequential ``Image_N`` labels.

        Analogous to the Markdown parser's ``extract_and_replace_images``.

        Args:
            html_content: HTML source string (should already have relative URLs
                absolutized via ``replace_relative_image_urls``).

        Returns:
            A 2-tuple of:
            - Modified HTML with ``alt`` attributes rewritten to ``Image_N``.
            - List of dicts describing each image.
        """
        soup = BeautifulSoup(html_content, "html.parser")
        images: List[Dict[str, str]] = []
        image_counter = 1

        for img_tag in soup.find_all("img"):
            src = img_tag.get("src", "").strip()
            if not src:
                srcset = img_tag.get("srcset", "")
                if srcset:
                    first_part = srcset.split(",")[0].split()
                    if first_part:
                        src = first_part[0].strip()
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
            images.append({
                "url": src,
                "alt_text": original_alt,
                "new_alt_text": new_alt,
            })
            image_counter += 1

        return str(soup), images

    def replace_relative_image_urls(self, html_string: str) -> str:
        """
        Replace all relative image URLs with absolute URLs.
        Absolute URLs are left unchanged.
        Base URL is automatically extracted from the HTML document.

        Args:
            html_string: HTML content as string

        Returns:
            Modified HTML string with absolute image URLs
        """
        return url_utils.replace_relative_image_urls(html_string)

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
    
    async def parse(
        self,
        content: bytes,
        record_name: str,
        config: dict[str, Any] | None = None,
    ) -> ParseResult:
        html_content = decode_text(content, html=True)

        html_content = html_content.strip()

        html_content = self.clean_html(html_content)
        html_content = self.replace_relative_image_urls(html_content)

        # Extract image URLs and convert to base64 (mirrors the Markdown flow)
        caption_map: Dict[str, str] = {}
        images_note: dict[str, str] = {}
        modified_html, images = self.extract_and_replace_images(html_content)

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

        from app.utils.html_markdown import html_to_markdown_async  # noqa: PLC0415
        from app.modules.parsers.pdf.docling_processor import DoclingProcessor  # noqa: PLC0415

        markdown = await html_to_markdown_async(modified_html)
        md_bytes = markdown.encode("utf-8")

        processor = DoclingProcessor(logger=self._logger, config=self._config_service)
        filename = f"{Path(record_name).stem}.md" if record_name else "document.md"
        doc = await processor.parse_document(filename, md_bytes)

        return ParseResult(
            raw_document=doc.model_dump_json(),
            metadata={"record_name": record_name, "caption_map": caption_map or None, **images_note},
        )
    
    async def parse_to_blocks(
        self,
        html_content: str,
        caption_map: Dict[str, str] | None = None,
        base_url: str | None = None,
        name: str | None = None,
    ) -> BlocksContainer:
        """Parse preprocessed HTML to ``BlocksContainer`` via the Docling pipeline.

        Caller must run ``clean_html`` and ``replace_relative_image_urls`` first.

        Args:
            html_content: Preprocessed HTML source string.
            caption_map: Optional mapping of image alt-text to base-64 data URIs.
            base_url: Unused; kept for protocol signature compatibility.
            name: Optional source filename or record name used for Docling ingestion.

        Returns:
            Populated ``BlocksContainer``.
        """
        from app.utils.html_markdown import html_to_markdown_async
        from app.modules.parsers.pdf.docling_processor import DoclingProcessor

        markdown = await html_to_markdown_async(html_content)
        md_bytes = markdown.encode("utf-8")

        processor = DoclingProcessor(logger=self._logger, config=self._config_service)
        filename = f"{Path(name).stem}.md" if name else "document.md"
        doc = await processor.parse_document(filename, md_bytes)
        container = await processor.create_blocks(doc)

        if caption_map:
            apply_caption_map(container, caption_map, self._logger)

        return container

