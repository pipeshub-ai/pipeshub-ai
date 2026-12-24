import logging
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Dict, cast

from app.config.constants.ai_models import OCRProvider
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pdfplumber.page import Page

    from app.config.configuration_service import ConfigurationService


class OCRStrategy(ABC):
    """Abstract base class for OCR strategies"""

    DOMINANT_IMAGE_AREA_RATIO = 0.5
    MAX_TEXT_WITH_DOMINANT_IMAGE = 250
    UNMAPPED_GLYPH_SHARE = 0.3
    MIN_UNMAPPED_GLYPHS = 20

    @staticmethod
    def _has_dominant_image(text, images, page_area) -> bool:
        """Check the dominant-image condition using extracted page data."""
        return (
            page_area > 0
            and len(text) < OCRStrategy.MAX_TEXT_WITH_DOMINANT_IMAGE
            and any(
                ((image.get("width") or 0) * (image.get("height") or 0))
                / page_area
                >= OCRStrategy.DOMINANT_IMAGE_AREA_RATIO
                for image in images
            )
        )

    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger

    @abstractmethod
    async def process_page(self, page) -> Dict[str, Any]:
        """Process a single page with OCR"""
        pass

    @abstractmethod
    async def load_document(self, content: bytes) -> None:
        """Load document content"""
        pass

    @staticmethod
    def has_unreadable_text(page: "Page") -> bool:
        """Whether much of the page's text layer is glyphs with no Unicode mapping.

        pdfplumber reports such glyphs as "(cid:N)"; the words exist only as
        pixels, so the page needs OCR like a scanned one.
        """
        glyphs = [c["text"] for c in page.chars if c["text"].strip()]
        unmapped = sum(1 for t in glyphs if t.startswith("(cid:"))
        return (
            unmapped >= OCRStrategy.MIN_UNMAPPED_GLYPHS
            and unmapped >= OCRStrategy.UNMAPPED_GLYPH_SHARE * len(glyphs)
        )

    @staticmethod
    def has_dominant_image_with_limited_text(page) -> bool:
        """Return whether a page is mostly one image with little native text."""
        text = (page.extract_text() or "").strip()
        page_area = page.width * page.height
        return OCRStrategy._has_dominant_image(text, page.images, page_area)

    @staticmethod
    def needs_ocr(page, logger) -> bool:
        """Determine if a page needs OCR processing"""
        try:
            text = (page.extract_text() or "").strip()
            words = page.extract_words()
            images = page.images
            page_area = page.width * page.height

            MIN_IMAGE_WIDTH = 100
            MIN_IMAGE_HEIGHT = 100
            LOW_DENSITY_THRESHOLD = 0.01
            MIN_TEXT_LENGTH = 100
            MIN_SIGNIFICANT_IMAGES = 2
            significant_images = sum(
                1 for img in images
                if (img.get("width") or 0) > MIN_IMAGE_WIDTH and (img.get("height") or 0) > MIN_IMAGE_HEIGHT
            )

            has_minimal_text = len(text) < MIN_TEXT_LENGTH
            has_significant_images = significant_images > MIN_SIGNIFICANT_IMAGES
            has_dominant_image = OCRStrategy._has_dominant_image(
                text, images, page_area
            )
            text_density = (
                sum((w["x1"] - w["x0"]) * (w["bottom"] - w["top"]) for w in words) / page_area
                if words and page_area > 0
                else 0
            )
            low_density = text_density < LOW_DENSITY_THRESHOLD

            return (
                (has_minimal_text and has_significant_images)
                or low_density
                or has_dominant_image
                or OCRStrategy.has_unreadable_text(page)
            )

        except Exception as e:
            logger.warning(f"Error in needs_ocr function: {error_text(e)}")
            return True


class OCRHandler:
    """Factory and facade for OCR processing.

    Strategies hold mutable per-document state (page images, temp PDF path),
    so each ``process_document`` call creates a fresh strategy instance.
    The handler itself is safe to share across concurrent requests.
    """

    def __init__(self, logger: logging.Logger, strategy_type: str, **kwargs: object) -> None:
        """
        Initialize OCR handler with specified strategy

        Args:
            strategy_type: Type of OCR strategy ("vlm_ocr")
            **kwargs: Strategy-specific configuration parameters
        """
        self.logger = logger
        self.provider = strategy_type
        self._strategy_kwargs = kwargs
        self.logger.info("Initializing OCR handler with strategy: %s", strategy_type)
        self._ensure_supported(strategy_type)

    def _ensure_supported(self, strategy_type: str) -> None:
        if strategy_type in (OCRProvider.VLM_OCR.value, OCRProvider.AZURE_DI.value):
            return
        self.logger.error(f"Unsupported OCR strategy: {strategy_type}")
        raise DocumentProcessingError(
            f"Unsupported OCR strategy: {strategy_type}",
            details={"strategy": strategy_type},
        )

    def _create_strategy(self, strategy_type: str, **kwargs: object) -> OCRStrategy:
        """Factory method to create appropriate OCR strategy"""
        self.logger.debug(f"Creating OCR strategy: {strategy_type}")
        self._ensure_supported(strategy_type)

        if strategy_type == OCRProvider.AZURE_DI.value:
            from app.modules.parsers.pdf.azure_di_ocr_strategy import (
                AzureDIOCRStrategy,
            )

            # The saved entry's provider and locality too: the provider decides from them whether a private workspace
            # may send it pages.
            entry = {
                "provider": OCRProvider.AZURE_DI.value,
                "locality": kwargs.get("locality"),
                "configuration": {"endpoint": kwargs.get("endpoint"), "apiKey": kwargs.get("key")},
            }
            return AzureDIOCRStrategy(self.logger, entry, cast("Any", kwargs.get("client_factory")))

        self.logger.debug("Creating VLM OCR strategy")
        from app.modules.parsers.pdf.vlm_ocr_strategy import (
            VLMOCRStrategy,
        )

        config = kwargs.get("config")
        if config is None:
            # VLM OCR resolves its model from the org's AI settings; without them it fails mid-document.
            raise ValueError("VLM OCR needs the configuration service (config=...)")
        return VLMOCRStrategy(
            logger=self.logger,
            config=cast("ConfigurationService", config),
            contain_page_refusals=bool(kwargs.get("contain_page_refusals", False)),
            remote_pages=cast("Callable[[str, int, bool], Awaitable[tuple[str, bool]]] | None", kwargs.get("remote_pages")),
        )

    async def process_document(
        self, content: bytes, *, remote_pages: "Callable[[str, int, bool], Awaitable[tuple[str, bool]]] | None" = None,
    ) -> Dict[str, Any]:
        """
        Process document using a fresh OCR strategy instance.

        Args:
            content: PDF document content as bytes
            remote_pages: reads a page in the trusted core (the record's paid calls run there); None: this process
                makes them itself

        Returns:
            Dict containing extracted text and layout information
        """
        self.logger.debug("Starting document processing")
        strategy = self._create_strategy(self.provider, **self._strategy_kwargs, remote_pages=remote_pages)
        self.logger.debug("Loading document")
        await strategy.load_document(content)
        return strategy.document_analysis_result
