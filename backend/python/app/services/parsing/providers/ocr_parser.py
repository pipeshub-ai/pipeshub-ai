"""Parser provider that uses OCR (VLM) for scanned PDFs."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from app.core import org_context
from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    MultimodalModelNotConfiguredError,
)
from app.models.blocks import (
    Block,
    BlocksContainer,
)
from app.modules.parsers.pdf.ocr_handler import OCRHandler
from app.modules.parsers.pdf.ocr_resolution import (
    PAGE_MARKDOWN_PROVIDERS,
    resolve_configured_ocr,
)
from app.services.paid_calls.caps import AiMode, OcrRoute
from app.services.paid_calls.context import RemoteRecord, current_remote_record
from app.services.paid_calls.remote_vlm import remote_page_reader
from app.services.parsing.interface import (
    IParser,
    ParseError,
    ParseErrorCode,
    ParseResult,
)
from app.services.parsing.text_fallback import INDEXING_NOTE_KEY
from app.utils.llm import load_ai_models
from app.utils.user_errors import unreadable_pages_note

if TYPE_CHECKING:
    from app.ai_mode.resolver import AiModeResolver
    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

OCR_REFUSED_IN_PRIVATE_MODE = (
    "This workspace runs in a private AI mode, and the parsing service does not read scanned pages in that mode, so "
    "nothing was sent to a model. Index with the parsing service off (USE_PARSING_SERVICE=false) to read them on "
    "this server."
)


class OcrRefusedInPrivateModeError(MultimodalModelNotConfiguredError):
    """The parsing service does not run OCR for an org in a private AI mode: its OCR is the VLM route, which the
    mode's OCR policy does not choose. Nothing was sent to a model. Final for the record, like a missing model, and
    read the same way by the callers: the text layer is used if there is one, else the record keeps this reason."""

    ocr_skipped = "private AI mode"

    def __init__(self) -> None:
        super().__init__(OCR_REFUSED_IN_PRIVATE_MODE)


class OCRParser:
    """Delegates to :class:`OCRHandler`, then converts output to BlocksContainer.

    With an AI mode resolver, an org in a private mode is refused before the handler runs (fail closed): the
    in-process indexing path is the one that applies the mode's OCR policy.
    """

    def __init__(
        self,
        ocr_handler: OCRHandler,
        md_parser: Any,
        ai_mode_resolver: AiModeResolver | None = None,
        config_service: ConfigurationService | None = None,
    ) -> None:
        self._handler = ocr_handler
        self._md_parser = md_parser
        self._ai_mode_resolver = ai_mode_resolver
        self._config_service = config_service

    async def _handler_for_org(self) -> OCRHandler:
        """The handler of the org's configured OCR provider (the same resolution as the in-process route), else the
        default handler, which reads with a model that can read images or refuses when there is none."""
        if self._config_service is None:
            return self._handler
        try:
            ai_models = await load_ai_models(self._config_service, raise_on_error=True)
        except Exception as e:
            raise AISettingsUnavailableError(
                "Could not read the workspace's AI settings", details={"error": str(e)}
            ) from e
        resolved = resolve_configured_ocr(logger, ai_models, self._config_service)
        return resolved.handler if resolved else self._handler

    async def _refuse_in_private_mode(self, config: dict[str, Any] | None) -> None:
        if self._ai_mode_resolver is None:
            return
        org_id = org_context.bound_org_id()  # the verified token's org, bound by the route's auth
        if not org_id:
            # No verified org: the mode cannot be known, so nothing is sent.
            raise OcrRefusedInPrivateModeError()
        # An undecidable mode raises what indexing already handles (retried, or the admin's reason).
        resolved = await self._ai_mode_resolver.resolve_for_indexing(org_id)
        if resolved.private:
            raise OcrRefusedInPrivateModeError()

    async def _read_in_core(self, remote: RemoteRecord, content: bytes) -> dict[str, Any]:
        """The record's pages read by the trusted core, under the plan core signed: nothing here reads the AI mode or
        the AI models. A route this process does not run itself is refused exactly as the in-process route refuses it."""
        caps = remote.paid.plan()
        if caps.mode is AiMode.PRIVATE or caps.ocr.route in (OcrRoute.REFUSED, OcrRoute.CPU_LOCAL, OcrRoute.GPU_LOCAL):
            raise OcrRefusedInPrivateModeError()
        if caps.ocr.route is not OcrRoute.VLM:
            raise MultimodalModelNotConfiguredError(
                "No multimodal LLM found in configuration. VLM OCR requires a multimodal LLM. Please configure at least "
                "one multimodal LLM.",
                details={"required": "multimodal LLM"},
            )
        return await self._handler.process_document(content, remote_pages=remote_page_reader(remote))

    def supported_formats(self) -> list[str]:
        return ["pdf"]

    async def parse(
        self,
        content: bytes,
        record_name: str,
        config: dict[str, Any] | None = None,
    ) -> ParseResult:
        remote = current_remote_record()
        if remote is not None:
            # The core's signed plan decides the route here, so the org's AI settings are not read.
            handler = self._handler
            ocr_result = await self._read_in_core(remote, content)
        else:
            await self._refuse_in_private_mode(config)
            handler = await self._handler_for_org()
            # Again after the settings read, which can take a while: a workspace that turned private meanwhile sends nothing.
            await self._refuse_in_private_mode(config)
            ocr_result = await handler.process_document(content)

        provider_name = getattr(handler, "provider", "")

        if provider_name in PAGE_MARKDOWN_PROVIDERS:
            block_containers = await self._process_vlm_ocr_result(ocr_result, record_name)
        else:
            raise ParseError(
                ParseErrorCode.PROVIDER_UNAVAILABLE,
                f"Unsupported OCR provider: '{provider_name}'",
            )

        metadata: dict[str, Any] = {"ocr_provider": provider_name, "record_name": record_name}
        unreadable = ocr_result.get("unreadable_pages")
        if unreadable:
            metadata[INDEXING_NOTE_KEY] = unreadable_pages_note(unreadable)
        return ParseResult(block_container=block_containers, metadata=metadata)

    async def _process_vlm_ocr_result(
        self, ocr_result: dict, record_name: str
    ) -> BlocksContainer:
        """VLM OCR → markdown per page → markdown parser → BlocksContainer."""
        pages = ocr_result.get("pages", [])
        all_blocks: list[Block] = []
        all_block_groups: list = []
        block_index_offset = 0
        block_group_index_offset = 0

        for page in pages:
            page_number = page.get("page_number")
            page_markdown = page.get("markdown", "")
            if not page_markdown.strip():
                continue

            page_bc = await self._md_parser.parse_to_blocks(page_markdown, page_number=page_number)
            if not page_bc:
                continue

            for block in page_bc.blocks:
                block.index = block.index + block_index_offset
                if block.parent_index is not None:
                    block.parent_index = block.parent_index + block_group_index_offset
                all_blocks.append(block)

            for bg in page_bc.block_groups:
                bg.index = bg.index + block_group_index_offset
                if bg.parent_index is not None:
                    bg.parent_index = bg.parent_index + block_group_index_offset
                if bg.children:
                    for r in bg.children.block_ranges:
                        r.start += block_index_offset
                        r.end += block_index_offset
                    for r in bg.children.block_group_ranges:
                        r.start += block_group_index_offset
                        r.end += block_group_index_offset
                all_block_groups.append(bg)

            block_index_offset = len(all_blocks)
            block_group_index_offset = len(all_block_groups)

        return BlocksContainer(blocks=all_blocks, block_groups=all_block_groups)

assert isinstance(OCRParser.__new__(OCRParser), IParser)
