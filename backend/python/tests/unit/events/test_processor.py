"""Tests for app.events.processor (Processor class and convert_record_dict_to_record).

Note: The EventProcessor class (mark_record_status, _check_duplicate_by_md5, on_event)
is defined in app.events.events and tested in test_events.py.
This file tests the Processor class and helper functions from app.events.processor.
"""

from collections.abc import AsyncGenerator, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.parsers.pdf.page_ocr import PdfPagesParsed

from app.config.constants.ai_models import OCRProvider
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.events.processor import Processor, convert_record_dict_to_record
from app.exceptions.indexing_exceptions import AISettingsUnavailableError, DocumentProcessingError, RecordDeletedError
from app.utils.llm import LLMNotConfiguredError, LLMUnavailableError
from app.services.docling.client import DoclingParseError
from app.models.entities import RecordType
from app.modules.parsers.text.plain_text_parser import plain_text_to_blocks
from app.services.messaging.config import IndexingEvent, PipelineEvent, PipelineEventData
import logging


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_processor():
    """Create a Processor with mocked dependencies."""
    logger = MagicMock()
    config_service = MagicMock()
    # Saved AI settings with no model: the vision check reads them.
    config_service.get_config = AsyncMock(return_value={})
    indexing_pipeline = MagicMock()
    graph_provider = AsyncMock()
    parsers = {}
    document_extractor = MagicMock()
    sink_orchestrator = MagicMock()

    with patch("app.events.processor.DoclingClient"), \
         patch("app.events.processor.DoclingProcessor"):
        proc = Processor(
            logger=logger,
            config_service=config_service,
            indexing_pipeline=indexing_pipeline,
            graph_provider=graph_provider,
            parsers=parsers,
            document_extractor=document_extractor,
            sink_orchestrator=sink_orchestrator,
        )
    return proc, logger, graph_provider, config_service


async def _record_gone(*_args: object, raise_on_error: bool = False, **_kwargs: object) -> None:
    """``get_document`` for a deleted record. None reads as a deletion only from a
    read that propagates graph errors, so a processor that drops
    ``raise_on_error=True`` fails every missing-record test that uses this."""
    assert raise_on_error, "get_document must pass raise_on_error=True to read None as a deletion"


async def _collect(async_gen):
    """Drain an async generator into a list."""
    results = []
    async for item in async_gen:
        results.append(item)
    return results


def _base_record_dict(**overrides):
    """Build a minimal record dict for convert_record_dict_to_record."""
    base = {
        "_key": "rec-1",
        "orgId": "org-1",
        "recordName": "Test Record",
        "recordType": "FILE",
        "indexingStatus": "NOT_STARTED",
        "version": 1,
        "origin": "UPLOAD",
        "connectorName": "KB",
        "connectorId": "conn-1",
        "externalRecordId": "ext-rec-1",
        "mimeType": "application/octet-stream",
        "createdAtTimestamp": 1000,
        "updatedAtTimestamp": 2000,
    }
    base.update(overrides)
    return base


# ===========================================================================
# convert_record_dict_to_record
# ===========================================================================


class TestConvertRecordDictToRecord:
    """Tests for convert_record_dict_to_record helper function."""

    def test_basic_conversion(self):
        """Converts a basic record dict to a Record object."""
        d = _base_record_dict()
        record = convert_record_dict_to_record(d)

        assert record.id == "rec-1"
        assert record.org_id == "org-1"
        assert record.record_name == "Test Record"
        assert record.record_type == RecordType.FILE
        assert record.record_status == ProgressStatus.NOT_STARTED
        assert record.version == 1

    def test_the_content_id_is_kept(self) -> None:
        # Background jobs rebuild a record from its document and find its stored content by it.
        assert convert_record_dict_to_record(_base_record_dict(virtualRecordId="v-1")).virtual_record_id == "v-1"
        assert convert_record_dict_to_record(_base_record_dict()).virtual_record_id is None

    def test_connector_name_maps_to_enum(self):
        """Known connectorName values map to Connectors enum."""
        d = _base_record_dict(connectorName="DRIVE")
        record = convert_record_dict_to_record(d)
        assert record.connector_name == Connectors.GOOGLE_DRIVE

    def test_none_connector_name_defaults_to_kb(self):
        """None connectorName defaults to KNOWLEDGE_BASE."""
        d = _base_record_dict(connectorName=None)
        record = convert_record_dict_to_record(d)
        assert record.connector_name == Connectors.KNOWLEDGE_BASE

    def test_unknown_connector_name_defaults_to_kb(self):
        """Unknown connectorName string defaults to KNOWLEDGE_BASE."""
        d = _base_record_dict(connectorName="NONEXISTENT")
        record = convert_record_dict_to_record(d)
        assert record.connector_name == Connectors.KNOWLEDGE_BASE

    def test_origin_connector(self):
        """CONNECTOR origin maps correctly."""
        d = _base_record_dict(origin="CONNECTOR")
        record = convert_record_dict_to_record(d)
        assert record.origin == OriginTypes.CONNECTOR

    def test_origin_upload(self):
        """UPLOAD origin maps correctly."""
        d = _base_record_dict(origin="UPLOAD")
        record = convert_record_dict_to_record(d)
        assert record.origin == OriginTypes.UPLOAD

    def test_unknown_origin_defaults_to_upload(self):
        """Unknown origin string defaults to UPLOAD."""
        d = _base_record_dict(origin="UNKNOWN_ORIGIN")
        record = convert_record_dict_to_record(d)
        assert record.origin == OriginTypes.UPLOAD

    def test_missing_origin_defaults_to_upload(self):
        """Missing origin key defaults to UPLOAD."""
        d = _base_record_dict()
        del d["origin"]
        record = convert_record_dict_to_record(d)
        assert record.origin == OriginTypes.UPLOAD

    def test_id_falls_back_to_id_field(self):
        """When _key is missing, falls back to 'id' field."""
        d = _base_record_dict()
        del d["_key"]
        d["id"] = "rec-via-id"
        record = convert_record_dict_to_record(d)
        assert record.id == "rec-via-id"

    def test_record_type_file(self):
        d = _base_record_dict(recordType="FILE")
        record = convert_record_dict_to_record(d)
        assert record.record_type == RecordType.FILE

    def test_record_type_mail(self):
        d = _base_record_dict(recordType="MAIL")
        record = convert_record_dict_to_record(d)
        assert record.record_type == RecordType.MAIL

    def test_record_type_webpage(self):
        d = _base_record_dict(recordType="WEBPAGE")
        record = convert_record_dict_to_record(d)
        assert record.record_type == RecordType.WEBPAGE

    def test_default_record_type_is_file(self):
        """Missing recordType defaults to FILE."""
        d = _base_record_dict()
        del d["recordType"]
        record = convert_record_dict_to_record(d)
        assert record.record_type == RecordType.FILE

    def test_default_indexing_status(self):
        """Missing indexingStatus defaults to NOT_STARTED."""
        d = _base_record_dict()
        del d["indexingStatus"]
        record = convert_record_dict_to_record(d)
        assert record.record_status == ProgressStatus.NOT_STARTED

    def test_completed_indexing_status(self):
        d = _base_record_dict(indexingStatus="COMPLETED")
        record = convert_record_dict_to_record(d)
        assert record.record_status == ProgressStatus.COMPLETED

    def test_default_version(self):
        """Missing version defaults to 1."""
        d = _base_record_dict()
        del d["version"]
        record = convert_record_dict_to_record(d)
        assert record.version == 1

    def test_mime_type_preserved(self):
        """mimeType is stored on the record."""
        d = _base_record_dict(mimeType="application/pdf")
        record = convert_record_dict_to_record(d)
        assert record.mime_type == "application/pdf"

    def test_mime_type_default(self):
        """Default mimeType from base dict is application/octet-stream."""
        d = _base_record_dict()
        record = convert_record_dict_to_record(d)
        assert record.mime_type == "application/octet-stream"

    def test_optional_fields_preserved(self):
        """Optional fields like webUrl, summaryDocumentId are mapped."""
        d = _base_record_dict(
            webUrl="https://example.com",
            summaryDocumentId="sum-1",
            externalRecordId="ext-1",
            externalRevisionId="rev-1",
        )
        record = convert_record_dict_to_record(d)
        assert record.weburl == "https://example.com"
        assert record.summary_document_id == "sum-1"
        assert record.external_record_id == "ext-1"
        assert record.external_revision_id == "rev-1"

    def test_timestamps_mapped(self):
        """Timestamps are mapped to record fields."""
        d = _base_record_dict(
            createdAtTimestamp=100,
            updatedAtTimestamp=200,
            sourceCreatedAtTimestamp=300,
            sourceLastModifiedTimestamp=400,
        )
        record = convert_record_dict_to_record(d)
        assert record.created_at == 100
        assert record.updated_at == 200
        assert record.source_created_at == 300
        assert record.source_updated_at == 400

    def test_is_vlm_ocr_processed_default(self):
        """isVLMOcrProcessed defaults to False."""
        d = _base_record_dict()
        record = convert_record_dict_to_record(d)
        assert record.is_vlm_ocr_processed is False

    def test_is_vlm_ocr_processed_true(self):
        d = _base_record_dict(isVLMOcrProcessed=True)
        record = convert_record_dict_to_record(d)
        assert record.is_vlm_ocr_processed is True

    def test_connector_id_mapped(self):
        d = _base_record_dict(connectorId="conn-42")
        record = convert_record_dict_to_record(d)
        assert record.connector_id == "conn-42"


# ===========================================================================
# Processor.__init__
# ===========================================================================


class TestProcessorInit:
    """Tests for Processor constructor."""

    def test_stores_all_dependencies(self):
        """All injected dependencies are stored."""
        proc, logger, gp, config_service = _make_processor()

        assert proc.logger is logger
        assert proc.graph_provider is gp
        assert proc.config_service is config_service
        logger.info.assert_called()  # "Initializing Processor"

    def test_docling_client_initialized(self):
        """DoclingClient is instantiated during init."""
        with patch("app.events.processor.DoclingClient") as mock_docling, \
             patch("app.events.processor.DoclingProcessor"):
            logger = MagicMock()
            Processor(
                logger=logger,
                config_service=MagicMock(),
                indexing_pipeline=MagicMock(),
                graph_provider=AsyncMock(),
                parsers={},
                document_extractor=MagicMock(),
                sink_orchestrator=MagicMock(),
            )
            mock_docling.assert_called_once()

    def test_processor_does_not_store_prev_virtual_record_id(self):
        """Reconciliation context is passed per-invocation, not stored on Processor."""
        proc, _, _, _ = _make_processor()
        assert not hasattr(proc, "_prev_virtual_record_id")


# ===========================================================================
# Processor._create_transform_context
# ===========================================================================


class TestCreateTransformContext:
    """Tests for Processor._create_transform_context."""

    def test_creates_context_with_defaults(self):
        """Creates TransformContext with record and defaults."""
        proc, _, _, _ = _make_processor()
        mock_record = MagicMock()

        with patch("app.events.processor.TransformContext") as MockCtx:
            proc._create_transform_context(mock_record)
            MockCtx.assert_called_once_with(
                record=mock_record,
                event_type=None,
                prev_virtual_record_id=None,
            )

    def test_creates_context_with_event_type(self):
        """Creates TransformContext with event_type passed through."""
        proc, _, _, _ = _make_processor()
        mock_record = MagicMock()

        with patch("app.events.processor.TransformContext") as MockCtx:
            proc._create_transform_context(mock_record, event_type="updateRecord")
            MockCtx.assert_called_once_with(
                record=mock_record,
                event_type="updateRecord",
                prev_virtual_record_id=None,
            )

    def test_creates_context_with_explicit_prev_virtual_record_id(self):
        """Uses explicitly provided prev_virtual_record_id argument."""
        proc, _, _, _ = _make_processor()
        mock_record = MagicMock()

        with patch("app.events.processor.TransformContext") as MockCtx:
            proc._create_transform_context(
                mock_record,
                event_type="newRecord",
                prev_virtual_record_id="prev-vr-123",
            )
            MockCtx.assert_called_once_with(
                record=mock_record,
                event_type="newRecord",
                prev_virtual_record_id="prev-vr-123",
            )


# ===========================================================================
# Processor.process_image
# ===========================================================================


class TestProcessImage:
    """Tests for Processor.process_image."""

    @pytest.mark.asyncio
    async def test_no_content_raises(self):
        """No content raises an exception."""
        proc, _, _, _ = _make_processor()

        with pytest.raises(Exception, match="No image data"):
            await _collect(proc.process_image("rec-1", None, "vr-1"))

    @pytest.mark.asyncio
    async def test_no_content_empty_bytes_raises(self):
        """Empty bytes raises an exception."""
        proc, _, _, _ = _make_processor()

        with pytest.raises(Exception, match="No image data"):
            await _collect(proc.process_image("rec-1", b"", "vr-1"))

    @pytest.mark.asyncio
    async def test_record_not_found_yields_both_events(self):
        """If record not found in DB, both phase events are still yielded."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.side_effect = _record_gone

        with pytest.raises(RecordDeletedError):
            await _collect(proc.process_image("rec-1", b"image-data", "vr-1"))

    @pytest.mark.asyncio
    async def test_non_multimodal_llm_sets_enable_multimodal_status(self):
        """Non-multimodal LLM/embedding sets ENABLE_MULTIMODAL_MODELS status."""
        proc, _, gp, config_service = _make_processor()
        gp.get_document.return_value = {
            "_key": "rec-1",
            "mimeType": "image/png",
            "recordType": "FILE",
        }

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {"isMultimodal": False})
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": False}

                events = await _collect(proc.process_image("rec-1", b"img", "vr-1"))

        assert len(events) == 2
        fields = gp.update_node.await_args.args[2]
        assert fields["indexingStatus"] == ProgressStatus.ENABLE_MULTIMODAL_MODELS.value

    @pytest.mark.asyncio
    async def test_text_only_indexing_model_with_a_vision_model_configured_reads_the_image(self) -> None:
        """A text-only indexing model does not leave an image unread when another configured model reads images."""
        proc, _, gp, config_service = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1", "mimeType": "image/png", "recordType": "FILE"}
        config_service.get_config = AsyncMock(return_value={"llm": [
            {"provider": "openAI", "isDefault": True, "configuration": {"model": "text"}},
            {"provider": "anthropic", "isMultimodal": True, "configuration": {"model": "vision"}},
        ]})
        parser = MagicMock()
        parser.parse_image.side_effect = RuntimeError("parsed")
        proc.parsers = {"png": parser}

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {"isMultimodal": False})
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": False}
                with pytest.raises(Exception, match="parsed"):
                    await _collect(proc.process_image("rec-1", b"img", "vr-1"))

        parser.parse_image.assert_called_once()
        gp.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_indexing_model_that_cannot_be_built_leaves_the_image_to_a_model_that_reads_images(self) -> None:
        """A default model whose entry cannot be built (an empty model name) reads no images; it must not fail the
        record when another configured model reads them."""
        proc, _, gp, config_service = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1", "mimeType": "image/png", "recordType": "FILE"}
        config_service.get_config = AsyncMock(return_value={"llm": [
            {"provider": "openAI", "isDefault": True, "configuration": {"model": ""}},
            {"provider": "anthropic", "isMultimodal": True, "configuration": {"model": "vision"}},
        ]})
        parser = MagicMock()
        parser.parse_image.side_effect = RuntimeError("parsed")
        proc.parsers = {"png": parser}

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.side_effect = ValueError("model name is empty")
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": False}
                with pytest.raises(Exception, match="parsed"):
                    await _collect(proc.process_image("rec-1", b"img", "vr-1"))

        parser.parse_image.assert_called_once()

    @pytest.mark.parametrize("error", [
        AISettingsUnavailableError("settings store down"), LLMNotConfiguredError(), LLMUnavailableError("down"),
    ])
    @pytest.mark.asyncio
    async def test_an_outage_or_a_missing_model_still_fails_the_image(self, error: Exception) -> None:
        """Only a model that cannot be built counts as one that reads no images; an outage is retried, and no model
        at all keeps its own answer."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1", "mimeType": "image/png", "recordType": "FILE"}
        parser = MagicMock()
        proc.parsers = {"png": parser}

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock, side_effect=error):
            with pytest.raises(Exception) as err:
                await _collect(proc.process_image("rec-1", b"img", "vr-1"))

        # A provider outage reaches the retry as the cause of the processor's catch-all, as every outage does.
        assert isinstance(err.value, type(error)) or isinstance(err.value.__cause__, type(error))
        parser.parse_image.assert_not_called()

    @pytest.mark.parametrize(("image_type", "mime"), [("bmp", "application/octet-stream"), ("tiff", None)])
    @pytest.mark.asyncio
    async def test_the_dispatched_type_picks_the_parser_when_the_stored_mime_names_none(self, image_type, mime) -> None:
        """A source that stored a generic mime for a .bmp reaches the image route by its extension; the parse follows
        the type the dispatch read, not the mime, which names no parser."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1", "mimeType": mime, "recordType": "FILE"}
        parser = MagicMock()
        parser.parse_image.side_effect = RuntimeError("parsed")
        proc.parsers = {image_type: parser, "png": MagicMock()}

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {"isMultimodal": True})
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": False}
                with pytest.raises(Exception, match="parsed"):
                    await _collect(proc.process_image("rec-1", b"img", "vr-1", image_type=image_type))

        parser.parse_image.assert_called_once_with(b"img", image_type)

    @pytest.mark.parametrize(
        ("parsing_before", "parsing_written"),
        [
            (ProgressStatus.IN_PROGRESS.value, ProgressStatus.ENABLE_MULTIMODAL_MODELS.value),
            (ProgressStatus.COMPLETED.value, None),
        ],
    )
    @pytest.mark.asyncio
    async def test_non_multimodal_never_leaves_a_parse_in_progress(self, parsing_before, parsing_written) -> None:
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {
            "_key": "rec-1",
            "mimeType": "image/png",
            "parsingStatus": parsing_before,
        }

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {"isMultimodal": False})
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": False}

                await _collect(proc.process_image("rec-1", b"img", "vr-1"))

        assert gp.update_node.await_args.args[2].get("parsingStatus") == parsing_written


# ===========================================================================
# Processor.process_pdf_with_docling
# ===========================================================================


class TestProcessPdfWithDoclingEvents:
    """Tests for Processor.process_pdf_with_docling."""

    @pytest.mark.asyncio
    async def test_docling_failure_reaches_the_caller(self):
        """A Docling parse error propagates: the caller falls back and logs it."""
        proc, _, gp, _ = _make_processor()
        proc.docling_client = AsyncMock()
        proc.docling_client.parse_pdf_batched.side_effect = DoclingParseError("Docling could not parse the document", status_code=422, reason="parse_failed")

        with pytest.raises(DoclingParseError):
            await _collect(
                proc.process_pdf_with_docling(
                    recordName="test.pdf",
                    recordId="rec-1",
                    pdf_binary=b"pdf-content",
                    virtual_record_id="vr-1",
                )
            )

    @pytest.mark.asyncio
    async def test_docling_success_yields_parsing_complete(self):
        """When Docling succeeds, yields parsing_complete first."""
        proc, _, gp, _ = _make_processor()
        proc.docling_client = AsyncMock()
        proc.docling_client.parse_pdf_batched.return_value = MagicMock()
        proc.docling_processor = AsyncMock()
        proc.docling_processor.create_blocks.return_value = MagicMock()
        gp.get_document.return_value = _base_record_dict(mimeType="application/pdf")

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline, \
             patch.object(proc, "_create_transform_context", return_value=MagicMock()):
            mock_pipeline_instance = AsyncMock()
            mock_pipeline.return_value = mock_pipeline_instance

            events = await _collect(
                proc.process_pdf_with_docling(
                    recordName="test.pdf",
                    recordId="rec-1",
                    pdf_binary=b"pdf-content",
                    virtual_record_id="vr-1",
                )
            )

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_a_non_retryable_error_while_building_blocks_passes_through_unchanged(self) -> None:
        """A table model call refused for good is not a Docling failure: as DOCLING_FAILED after
        PARSING_COMPLETE it became a retryable 'Docling failed after parsing completed'."""
        from app.exceptions.non_retryable import NonRetryableError
        from app.services.messaging.error_classifier import (
            MessageErrorClassifier,
            MessageErrorType,
        )

        stop = NonRetryableError("refused for good")
        proc, _, _gp, _ = _make_processor()
        proc.docling_client = AsyncMock()
        proc.docling_client.parse_pdf_batched.return_value = MagicMock()
        proc.docling_processor = AsyncMock()
        proc.docling_processor.create_blocks.side_effect = stop

        events = proc.process_pdf_with_docling(
            recordName="test.pdf",
            recordId="rec-1",
            pdf_binary=b"pdf-content",
            virtual_record_id="vr-1",
        )
        assert (await events.__anext__()).event == "parsing_complete"
        with pytest.raises(NonRetryableError) as raised:
            await events.__anext__()  # the stop itself, not a docling_failed event

        assert raised.value is stop
        assert MessageErrorClassifier.classify_by_exception(raised.value) == MessageErrorType.TERMINAL

    @pytest.mark.asyncio
    async def test_a_provider_that_cannot_serve_now_passes_through_with_its_wait(self) -> None:
        """As DOCLING_FAILED it became 'Docling failed after parsing completed', which names no wait and spends an attempt."""
        from app.modules.indexing.rate_limit_deferral import provider_rate_limit_wait
        from app.services.llm_gateway.gateway import RateLimited

        limited = RateLimited("slow down", provider="p", retry_after=120.0)
        proc, _, _gp, _ = _make_processor()
        proc.docling_client = AsyncMock()
        proc.docling_client.parse_pdf_batched.return_value = MagicMock()
        proc.docling_processor = AsyncMock()
        proc.docling_processor.create_blocks.side_effect = limited

        with pytest.raises(RateLimited) as raised:
            await _collect(proc.process_pdf_with_docling(
                recordName="test.pdf", recordId="rec-1", pdf_binary=b"pdf-content", virtual_record_id="vr-1",
            ))

        assert provider_rate_limit_wait(raised.value) == 120.0


# ===========================================================================
# Processor.process_pdf_with_pdf_plumber
# ===========================================================================


class TestProcessPdfWithPyMuPDFEvents:
    """Tests for Processor.process_pdf_with_pdf_plumber."""

    @pytest.mark.asyncio
    async def test_record_not_found_yields_indexing_complete(self):
        """When record not found after parsing, yields indexing_complete."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.side_effect = _record_gone

        with patch("app.events.processor.PDFPlumberOpenCVProcessor") as mock_pymupdf:
            mock_instance = AsyncMock()
            mock_instance.parse_document_with_page_ocr = AsyncMock(return_value=PdfPagesParsed(pages=[]))
            mock_instance.create_blocks.return_value = []
            mock_pymupdf.return_value = mock_instance

            with pytest.raises(RecordDeletedError):
                await _collect(
                    proc.process_pdf_with_pdf_plumber(
                        recordName="test.pdf",
                        recordId="rec-1",
                        pdf_binary=b"pdf",
                        virtual_record_id="vr-1",
                    )
                )

        # Should have parsing_complete, then indexing_complete

    @pytest.mark.asyncio
    async def test_appends_pdf_extension(self):
        """Appends .pdf to record name if not present."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="application/pdf")

        with patch("app.events.processor.PDFPlumberOpenCVProcessor") as mock_pymupdf:
            mock_instance = AsyncMock()
            mock_instance.parse_document_with_page_ocr = AsyncMock(return_value=PdfPagesParsed(pages=[]))
            mock_instance.create_blocks.return_value = []
            mock_pymupdf.return_value = mock_instance

            with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
                mock_pipeline.return_value = AsyncMock()

                await _collect(
                    proc.process_pdf_with_pdf_plumber(
                        recordName="test",  # no .pdf extension
                        recordId="rec-1",
                        pdf_binary=b"pdf",
                        virtual_record_id="vr-1",
                    )
                )

        # parse_document should receive "test.pdf"
        call_args = mock_instance.parse_document_with_page_ocr.call_args[0]
        assert call_args[0] == "test.pdf"


# ===========================================================================
# Processor.process_docx_document
# ===========================================================================


class TestProcessDocxDocumentEvents:
    """Tests for Processor.process_docx_document."""

    @pytest.mark.asyncio
    async def test_record_not_found_yields_indexing_complete(self):
        """When record not found after parsing, yields indexing_complete."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.side_effect = _record_gone

        mock_instance = AsyncMock()
        mock_instance.parse_document.return_value = MagicMock()
        mock_instance.create_blocks.return_value = MagicMock()
        proc.docling_processor = mock_instance

        with pytest.raises(RecordDeletedError):
            await _collect(
                proc.process_docx_document(
                    recordName="test.docx",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    docx_binary=b"docx",
                    virtual_record_id="vr-1",
                )
            )


    @pytest.mark.asyncio
    async def test_success_yields_both_events(self):
        """Successful processing yields parsing_complete then indexing_complete."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="application/vnd.openxmlformats-officedocument.wordprocessingml.document")

        mock_instance = AsyncMock()
        mock_instance.parse_document.return_value = MagicMock()
        mock_instance.create_blocks.return_value = MagicMock()
        proc.docling_processor = mock_instance

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value = AsyncMock()

            events = await _collect(
                proc.process_docx_document(
                    recordName="test.docx",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    docx_binary=b"docx",
                    virtual_record_id="vr-1",
                )
            )

        assert len(events) == 2
        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_exception_propagates(self):
        """Exceptions during processing propagate wrapped in DocumentProcessingError."""
        proc, _, gp, _ = _make_processor()

        proc.docling_processor.parse_document = AsyncMock(
            side_effect=RuntimeError("parse error")
        )

        with pytest.raises(DocumentProcessingError, match="parse error"):
            await _collect(
                proc.process_docx_document(
                    recordName="test.docx",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    docx_binary=b"docx",
                    virtual_record_id="vr-1",
                )
            )


# ===========================================================================
# Processor.process_doc_document
# ===========================================================================


class TestProcessDocDocumentDelegation:
    """Tests for Processor.process_doc_document."""

    @pytest.mark.asyncio
    async def test_delegates_to_docx_processor(self):
        """DOC processing converts to DOCX then delegates."""
        proc, _, gp, _ = _make_processor()

        mock_parser = MagicMock()
        mock_parser.convert_doc_to_docx_async = AsyncMock(return_value=b"docx-content")
        proc.parsers["doc"] = mock_parser

        async def mock_docx(*args, **kwargs):
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        with patch.object(proc, "process_docx_document", side_effect=mock_docx):
            events = await _collect(
                proc.process_doc_document(
                    recordName="test.doc",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    doc_binary=b"doc",
                    virtual_record_id="vr-1",
                )
            )

        assert len(events) == 2
        mock_parser.convert_doc_to_docx_async.assert_awaited_once()


# ===========================================================================
# Processor.process_blocks
# ===========================================================================


class TestProcessBlocksInputTypes:
    """Tests for Processor.process_blocks."""

    @pytest.mark.asyncio
    async def test_bytes_input_decoded(self):
        """Bytes input is decoded to string then parsed as JSON."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        import json
        blocks_data = json.dumps({"blocks": [], "block_groups": []}).encode("utf-8")

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value = AsyncMock()
            with patch.object(proc, "_process_blockgroups", new_callable=AsyncMock) as mock_bg:
                from app.models.blocks import BlocksContainer
                mock_bg.return_value = BlocksContainer(blocks=[], block_groups=[])
                with patch("app.events.processor.enhance_tables_with_llm", new_callable=AsyncMock):
                    events = await _collect(
                        proc.process_blocks(
                            recordName="test",
                            recordId="rec-1",
                            version=1,
                            source="upload",
                            orgId="org-1",
                            blocks_data=blocks_data,
                            virtual_record_id="vr-1",
                        )
                    )

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_dict_input_handled(self):
        """Dict input is used directly."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        blocks_data = {"blocks": [], "block_groups": []}

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value = AsyncMock()
            with patch.object(proc, "_process_blockgroups", new_callable=AsyncMock) as mock_bg:
                from app.models.blocks import BlocksContainer
                mock_bg.return_value = BlocksContainer(blocks=[], block_groups=[])
                with patch("app.events.processor.enhance_tables_with_llm", new_callable=AsyncMock):
                    events = await _collect(
                        proc.process_blocks(
                            recordName="test",
                            recordId="rec-1",
                            version=1,
                            source="upload",
                            orgId="org-1",
                            blocks_data=blocks_data,
                            virtual_record_id="vr-1",
                        )
                    )

        assert len(events) == 2

    @pytest.mark.asyncio
    async def test_invalid_type_raises(self):
        """Invalid blocks_data type raises ValueError."""
        proc, _, gp, _ = _make_processor()

        with pytest.raises(Exception):
            await _collect(
                proc.process_blocks(
                    recordName="test",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    blocks_data=12345,
                    virtual_record_id="vr-1",
                )
            )

    @pytest.mark.asyncio
    async def test_record_not_found_yields_indexing_complete(self):
        """When record not found, yields indexing_complete."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.side_effect = _record_gone

        blocks_data = {"blocks": [], "block_groups": []}

        with patch.object(proc, "_process_blockgroups", new_callable=AsyncMock) as mock_bg:
            from app.models.blocks import BlocksContainer
            mock_bg.return_value = BlocksContainer(blocks=[], block_groups=[])
            with patch("app.events.processor.enhance_tables_with_llm", new_callable=AsyncMock):
                with pytest.raises(RecordDeletedError):
                    await _collect(
                        proc.process_blocks(
                            recordName="test",
                            recordId="rec-1",
                            version=1,
                            source="upload",
                            orgId="org-1",
                            blocks_data=blocks_data,
                            virtual_record_id="vr-1",
                        )
                    )



# ===========================================================================
# Processor._mark_record
# ===========================================================================


class TestMarkRecordOutcomes:
    """Tests for Processor._mark_record."""

    @pytest.mark.asyncio
    async def test_record_not_found_raises(self):
        """Raises DocumentProcessingError when record not found."""
        from app.exceptions.indexing_exceptions import DocumentProcessingError
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = None

        with pytest.raises(DocumentProcessingError, match="Record not found"):
            await proc._mark_record("rec-1", ProgressStatus.EMPTY)

    @pytest.mark.asyncio
    async def test_update_failure_logs_and_returns(self):
        # Failed status writes are non-fatal: log a warning and return so the
        # caller can still complete the pipeline attempt.
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1"}
        gp.update_node.return_value = False

        await proc._mark_record("rec-1", ProgressStatus.EMPTY)

        proc.logger.warning.assert_called()
        assert "Failed to update indexing status" in proc.logger.warning.call_args.args[0]

    @staticmethod
    def _written(gp) -> dict:
        return next(a for a in gp.update_node.await_args.args if isinstance(a, dict))

    @pytest.mark.asyncio
    async def test_an_empty_record_no_longer_has_an_indexed_copy(self) -> None:
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1"}
        gp.update_node.return_value = True

        await proc._mark_record("rec-1", ProgressStatus.EMPTY)

        assert self._written(gp)["hasIndexedCopy"] is False

    @pytest.mark.asyncio
    async def test_a_failed_reindex_keeps_the_indexed_copy(self) -> None:
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1"}
        gp.update_node.return_value = True

        await proc._mark_record("rec-1", ProgressStatus.FAILED)

        assert "hasIndexedCopy" not in self._written(gp)

    @pytest.mark.asyncio
    async def test_successful_mark(self):
        """Successfully marks record status."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1"}
        gp.update_node.return_value = True

        await proc._mark_record("rec-1", ProgressStatus.EMPTY)

        gp.update_node.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_extra_fields_land_in_the_one_status_write_and_win_over_derived_ones(self) -> None:
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1"}
        gp.update_node.return_value = True

        await proc._mark_record(
            "rec-1", ProgressStatus.FILE_TYPE_NOT_SUPPORTED, reason="why",
            extra_fields={"contentRev": "x:abc", "hasIndexedCopy": False},
        )

        gp.update_node.assert_awaited_once()
        written = self._written(gp)
        assert written["indexingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
        assert written["reason"] == "why"
        assert written["contentRev"] == "x:abc" and written["hasIndexedCopy"] is False

    @pytest.mark.asyncio
    async def test_a_refusal_leaves_no_parse_in_progress_for_the_stale_scan(self) -> None:
        """A refusal after the run marked the parse IN_PROGRESS is final: the parse status ends with the refusal, so the stale
        scan (which requeues an IN_PROGRESS parse) does not take the record back."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1", "parsingStatus": ProgressStatus.IN_PROGRESS.value}
        gp.update_node.return_value = True

        await proc._mark_record("rec-1", ProgressStatus.FILE_TYPE_NOT_SUPPORTED, reason="why")

        written = self._written(gp)
        assert written["parsingStatus"] == ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value
        assert written["processingStartedAt"] is None

    @pytest.mark.asyncio
    async def test_no_extra_fields_is_the_write_without_them(self) -> None:
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1"}
        gp.update_node.return_value = True

        await proc._mark_record("rec-1", ProgressStatus.FAILED)
        plain = self._written(gp)
        gp.update_node.reset_mock()
        await proc._mark_record("rec-1", ProgressStatus.FAILED, extra_fields=None)

        def stable(fields: dict) -> dict:  # the clock fields differ by a millisecond between two writes
            return {k: v for k, v in fields.items() if "imestamp" not in k and not k.endswith("At")}

        assert stable(self._written(gp)) == stable(plain)
        assert set(self._written(gp)) == set(plain)
        assert "contentRev" not in plain


# ===========================================================================
# Processor.process_excel_document
# ===========================================================================


class TestProcessExcelDocumentEmptyAndMissing:
    """Tests for Processor.process_excel_document."""

    @pytest.mark.asyncio
    async def test_empty_binary_marks_empty(self):
        """Empty binary marks record as EMPTY."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1"}
        gp.batch_update_nodes.return_value = True

        mock_parser = MagicMock()
        proc.parsers["xlsx"] = mock_parser

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {})

            events = await _collect(
                proc.process_excel_document(
                    recordName="test.xlsx",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    excel_binary=b"",
                    virtual_record_id="vr-1",
                )
            )

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_record_not_found_yields_indexing_complete(self):
        """When record not found after parsing, yields indexing_complete."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.side_effect = _record_gone

        mock_parser = MagicMock()
        mock_parser.new_document_parser.return_value = mock_parser
        mock_parser.load_workbook_from_binary = MagicMock()
        mock_parser.create_blocks = AsyncMock(return_value=MagicMock())
        proc.parsers["xlsx"] = mock_parser

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {})

            with pytest.raises(RecordDeletedError):
                await _collect(
                    proc.process_excel_document(
                        recordName="test.xlsx",
                        recordId="rec-1",
                        version=1,
                        source="upload",
                        orgId="org-1",
                        excel_binary=b"some-data",
                        virtual_record_id="vr-1",
                    )
                )



# ===========================================================================
# Processor.process_xls_document
# ===========================================================================


class TestProcessXlsDocumentDelegation:
    """Tests for Processor.process_xls_document."""

    @pytest.mark.asyncio
    async def test_delegates_to_excel_processor(self):
        """XLS converts to XLSX then delegates."""
        proc, _, gp, _ = _make_processor()

        mock_parser = MagicMock()
        mock_parser.convert_xls_to_xlsx_async = AsyncMock(return_value=b"xlsx-content")
        proc.parsers["xls"] = mock_parser

        async def mock_excel(*args, **kwargs):
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        with patch.object(proc, "process_excel_document", side_effect=mock_excel):
            events = await _collect(
                proc.process_xls_document(
                    recordName="test.xls",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    xls_binary=b"xls",
                    virtual_record_id="vr-1",
                )
            )

        assert len(events) == 2


# ===========================================================================
# Processor.process_html_document
# ===========================================================================


class TestProcessHtmlDocument:
    """Tests for Processor.process_html_document."""

    @pytest.mark.asyncio
    async def test_parses_html_and_runs_indexing_pipeline(self):
        """HTML is parsed to blocks and indexed via IndexingPipeline."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        mock_html_parser = MagicMock()
        mock_html_parser.clean_html = MagicMock(side_effect=lambda x: x)
        mock_html_parser.replace_relative_image_urls = MagicMock(return_value="<p>Test</p>")
        mock_html_parser.extract_and_replace_images = MagicMock(
            return_value=("<p>Test</p>", [])
        )
        mock_html_parser.parse_to_blocks = AsyncMock(return_value=MagicMock(blocks=[], block_groups=[]))
        proc.parsers["html"] = mock_html_parser

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value.apply = AsyncMock()
            events = await _collect(
                proc.process_html_document(
                    recordName="test.html",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    html_binary=b"<p>Test</p>",
                    virtual_record_id="vr-1",
                )
            )

        mock_html_parser.parse_to_blocks.assert_awaited_once_with(
            "<p>Test</p>", caption_map=None, name="test.html"
        )
        mock_pipeline.return_value.apply.assert_awaited_once()
        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"


# ===========================================================================
# Processor.process_md_document
# ===========================================================================


class TestProcessMdDocumentInputs:
    """Tests for Processor.process_md_document."""

    @pytest.mark.asyncio
    async def test_empty_markdown_marks_empty(self):
        """Empty markdown content marks record as EMPTY."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1"}
        gp.batch_update_nodes.return_value = True

        mock_parser = MagicMock()
        proc.parsers["md"] = mock_parser

        events = await _collect(
            proc.process_md_document(
                recordName="test.md",
                recordId="rec-1",
                md_binary=b"   ",
                virtual_record_id="vr-1",
            )
        )

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_bytes_input_decoded(self):
        """Bytes input is decoded to string."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        mock_parser = MagicMock()
        mock_parser.extract_and_replace_images.return_value = ("# Hello", [])
        mock_parser.parse_to_blocks = AsyncMock(return_value=MagicMock(blocks=[], block_groups=[]))
        proc.parsers["md"] = mock_parser

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value = AsyncMock()

            events = await _collect(
                proc.process_md_document(
                    recordName="test.md",
                    recordId="rec-1",
                    md_binary=b"# Hello World",
                    virtual_record_id="vr-1",
                )
            )

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"


# ===========================================================================
# Processor.process_mdx_document
# ===========================================================================


class TestProcessMdxDocumentConversion:
    """Tests for Processor.process_mdx_document."""

    @pytest.mark.asyncio
    async def test_converts_mdx_to_md_and_delegates(self):
        """MDX is converted to MD then delegated."""
        proc, _, gp, _ = _make_processor()

        mock_parser = MagicMock()
        mock_parser.convert_mdx_to_md.return_value = "# Converted"
        proc.parsers["mdx"] = mock_parser

        async def mock_md(*args, **kwargs):
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        with patch.object(proc, "process_md_document", side_effect=mock_md):
            events = await _collect(
                proc.process_mdx_document(
                    recordName="test.mdx",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    mdx_content="# Test MDX",
                    virtual_record_id="vr-1",
                )
            )

        assert len(events) == 2


# ===========================================================================
# Processor._separate_block_groups_by_index
# ===========================================================================


class TestSeparateBlockGroupsByIndexBasic:
    """Tests for Processor._separate_block_groups_by_index."""

    def test_separates_by_index(self):
        proc, _, _, _ = _make_processor()

        bg_with = MagicMock()
        bg_with.index = 0
        bg_without = MagicMock()
        bg_without.index = None

        with_idx, without_idx = proc._separate_block_groups_by_index([bg_with, bg_without])

        assert len(with_idx) == 1
        assert len(without_idx) == 1

    def test_all_with_index(self):
        proc, _, _, _ = _make_processor()

        bg1 = MagicMock()
        bg1.index = 0
        bg2 = MagicMock()
        bg2.index = 1

        with_idx, without_idx = proc._separate_block_groups_by_index([bg1, bg2])

        assert len(with_idx) == 2
        assert len(without_idx) == 0

    def test_empty_list(self):
        proc, _, _, _ = _make_processor()

        with_idx, without_idx = proc._separate_block_groups_by_index([])

        assert with_idx == []
        assert without_idx == []


# ===========================================================================
# Processor.process_txt_document
# ===========================================================================


class TestProcessTxtDocumentDelegation:
    """Tests for Processor.process_txt_document."""

    @pytest.mark.asyncio
    async def test_delegates_to_md_processor(self):
        """TXT is decoded and delegated to md processor."""
        proc, _, _, _ = _make_processor()

        async def mock_md(*args, **kwargs):
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        with patch.object(proc, "process_md_document", side_effect=mock_md):
            events = await _collect(
                proc.process_txt_document(
                    recordName="test.txt",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    txt_binary=b"Hello world",
                    virtual_record_id="vr-1",
                    recordType="FILE",
                    connectorName="",
                    origin="UPLOAD",
                )
            )

        assert len(events) == 2

# ===========================================================================
# Processor.process_pptx_document
# ===========================================================================


class TestProcessPptxDocumentEvents:
    """Tests for Processor.process_pptx_document."""

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """When record not found, yields indexing_complete."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.side_effect = _record_gone

        mock_instance = AsyncMock()
        mock_instance.parse_document.return_value = MagicMock()
        mock_instance.create_blocks.return_value = MagicMock()
        proc.docling_processor = mock_instance

        with pytest.raises(RecordDeletedError):
            await _collect(
                proc.process_pptx_document(
                    recordName="test.pptx",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    pptx_binary=b"pptx",
                    virtual_record_id="vr-1",
                )
            )


    @pytest.mark.asyncio
    async def test_success(self):
        """Successful processing yields both events."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        mock_instance = AsyncMock()
        mock_instance.parse_document.return_value = MagicMock()
        mock_instance.create_blocks.return_value = MagicMock()
        proc.docling_processor = mock_instance

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value = AsyncMock()

            events = await _collect(
                proc.process_pptx_document(
                    recordName="test.pptx",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    pptx_binary=b"pptx",
                    virtual_record_id="vr-1",
                )
            )

        assert len(events) == 2


# ===========================================================================
# Processor.process_ppt_document
# ===========================================================================


class TestProcessPptDocument:
    """Tests for Processor.process_ppt_document."""

    @pytest.mark.asyncio
    async def test_converts_ppt_to_pptx_and_delegates(self):
        proc, _, _, _ = _make_processor()

        mock_parser = MagicMock()
        mock_parser.convert_ppt_to_pptx_async = AsyncMock(return_value=b"pptx-content")
        proc.parsers["ppt"] = mock_parser

        async def mock_pptx(*args, **kwargs):
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        with patch.object(proc, "process_pptx_document", side_effect=mock_pptx):
            events = await _collect(
                proc.process_ppt_document(
                    recordName="test.ppt",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    ppt_binary=b"ppt",
                    virtual_record_id="vr-1",
                )
            )

        assert len(events) == 2
        mock_parser.convert_ppt_to_pptx_async.assert_awaited_once()


# ===========================================================================
# Processor.process_delimited_document
# ===========================================================================


class TestProcessDelimitedDocument:
    """Tests for Processor.process_delimited_document."""

    @pytest.mark.asyncio
    async def test_empty_file_marks_empty(self):
        """Empty file yields both events and marks empty."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1"}
        gp.batch_update_nodes.return_value = True

        mock_parser = MagicMock()
        mock_parser.read_raw_rows.return_value = []
        proc.parsers["csv"] = mock_parser

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {})

            events = await _collect(
                proc.process_delimited_document(
                    recordName="test.csv",
                    recordId="rec-1",
                    file_binary=b"",
                    virtual_record_id="vr-1",
                )
            )

        assert len(events) == 2

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """Record not found yields both events."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.side_effect = _record_gone

        mock_parser = MagicMock()
        mock_parser.read_raw_rows.return_value = [["a", "b"]]
        proc.parsers["csv"] = mock_parser

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {})

            with pytest.raises(RecordDeletedError):
                await _collect(
                    proc.process_delimited_document(
                        recordName="test.csv",
                        recordId="rec-1",
                        file_binary=b"a,b\n1,2",
                        virtual_record_id="vr-1",
                    )
                )


    @pytest.mark.asyncio
    async def test_success(self):
        """Successful processing yields both events."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        mock_parser = MagicMock()
        mock_parser.read_raw_rows.return_value = [["a", "b"], ["1", "2"]]
        mock_parser.find_tables_in_csv.return_value = [[["a", "b"], ["1", "2"]]]
        mock_parser.get_blocks_from_csv_with_multiple_tables = AsyncMock(return_value=MagicMock())
        proc.parsers["csv"] = mock_parser

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {})
            with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
                mock_pipeline.return_value = AsyncMock()

                events = await _collect(
                    proc.process_delimited_document(
                        recordName="test.csv",
                        recordId="rec-1",
                        file_binary=b"a,b\n1,2",
                        virtual_record_id="vr-1",
                    )
                )

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_uses_custom_extension(self):
        """Uses custom extension parser when provided."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = {"_key": "rec-1"}
        gp.batch_update_nodes.return_value = True

        mock_parser = MagicMock()
        mock_parser.read_raw_rows.return_value = []
        proc.parsers["tsv"] = mock_parser

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {})

            events = await _collect(
                proc.process_delimited_document(
                    recordName="test.tsv",
                    recordId="rec-1",
                    file_binary=b"",
                    virtual_record_id="vr-1",
                    extension="tsv",
                )
            )

        assert len(events) == 2


# ===========================================================================
# Processor.process_image - successful processing path
# ===========================================================================


class TestProcessImageSuccess:
    """Tests for successful image processing."""

    @pytest.mark.asyncio
    async def test_multimodal_processes_through_pipeline(self):
        """When both LLM and embedding are multimodal, processes image fully."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(
            mimeType="image/png",
            recordType="FILE",
        )

        mock_parser = MagicMock()
        mock_parser.parse_image.return_value = MagicMock()
        proc.parsers[".png"] = mock_parser

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {"isMultimodal": True})
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": True}
                with patch("app.events.processor.get_extension_from_mimetype", return_value=".png"):
                    with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
                        mock_pipeline.return_value = AsyncMock()

                        events = await _collect(proc.process_image("rec-1", b"imgdata", "vr-1"))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_the_image_is_decoded_off_the_event_loop(self) -> None:
        """Decoding a picture (every frame of a TIFF) is CPU-bound, so it runs in a worker thread."""
        import threading

        proc, _, gp, _ = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="image/tiff", recordType="FILE")
        threads: list[int] = []
        mock_parser = MagicMock()
        mock_parser.parse_image.side_effect = lambda *_: threads.append(threading.get_ident()) or MagicMock()
        proc.parsers["tiff"] = mock_parser

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {"isMultimodal": True})
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": True}
                with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
                    mock_pipeline.return_value = AsyncMock()
                    await _collect(proc.process_image("rec-1", b"imgdata", "vr-1"))

        assert threads and threads[0] != threading.get_ident()


# ===========================================================================
# Processor.process_image - additional paths (lines 145, 154-157, 165, 170)
# ===========================================================================


class TestProcessImageAdditional:
    """Additional tests for process_image edge cases."""

    @pytest.mark.asyncio
    async def test_no_content_raises(self):
        """Should raise when content is None."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="image/png")

        with pytest.raises(Exception, match="No image data"):
            await _collect(proc.process_image("rec-1", None, "vr-1"))

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """Should yield both events when record is None."""
        proc, _, gp, config = _make_processor()
        gp.get_document.side_effect = _record_gone

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {"isMultimodal": True})
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": True}
                with pytest.raises(RecordDeletedError):
                    await _collect(proc.process_image("rec-1", b"imgdata", "vr-1"))

    @pytest.mark.asyncio
    async def test_no_multimodal_sets_enable_status(self):
        """When neither embedding nor LLM is multimodal, should set ENABLE_MULTIMODAL_MODELS."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="image/png")
        gp.update_node.return_value = True

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {"isMultimodal": False})
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": False}
                events = await _collect(proc.process_image("rec-1", b"imgdata", "vr-1"))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_no_multimodal_update_failure_still_completes(self):
        # Failed status writes are non-fatal: warn and still yield completion
        # events so semaphores are released.
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="image/png")
        gp.update_node.return_value = False

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {"isMultimodal": False})
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": False}
                events = await _collect(proc.process_image("rec-1", b"imgdata", "vr-1"))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"
        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_no_mime_type_raises(self):
        """When record has no mimeType, should raise."""
        proc, _, gp, config = _make_processor()
        record = _base_record_dict(mimeType=None)
        gp.get_document.return_value = record

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {"isMultimodal": True})
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": True}
                with pytest.raises(Exception, match="No mime type"):
                    await _collect(proc.process_image("rec-1", b"imgdata", "vr-1"))

    @pytest.mark.asyncio
    async def test_unsupported_extension_raises(self):
        """When parser for extension is not found, should raise."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="image/png")
        proc.parsers = {}  # No parsers

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {"isMultimodal": True})
            with patch("app.events.processor.get_embedding_model_config", new_callable=AsyncMock) as mock_emb:
                mock_emb.return_value = {"isMultimodal": True}
                with patch("app.events.processor.get_extension_from_mimetype", return_value=".png"):
                    with pytest.raises(Exception, match="Unsupported extension"):
                        await _collect(proc.process_image("rec-1", b"imgdata", "vr-1"))


# ===========================================================================
# Processor.process_gmail_message (lines 215-217)
# ===========================================================================


class TestProcessGmailMessage:
    """Tests for process_gmail_message."""

    @pytest.mark.asyncio
    async def test_delegates_to_html_processing(self):
        """Should delegate to process_html_document."""
        proc, _, gp, config = _make_processor()

        async def mock_html(*args, **kwargs):
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        proc.process_html_document = mock_html
        events = await _collect(proc.process_gmail_message(
            "email.html", "rec-1", 1, "gmail", "org-1", b"<html>hi</html>", "vr-1"
        ))
        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_error_propagates(self, caplog):
        """Errors from html processing propagate, unlogged: the consumer's index.end writes them once."""
        proc, _, gp, config = _make_processor()
        proc.logger = logging.getLogger("test.p6.processor")

        async def failing_html(*args, **kwargs):
            raise Exception("html failed")
            yield  # noqa

        proc.process_html_document = failing_html
        with pytest.raises(Exception, match="html failed"):
            await _collect(proc.process_gmail_message(
                "email.html", "rec-1", 1, "gmail", "org-1", b"<html>hi</html>", "vr-1"
            ))
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    @pytest.mark.asyncio
    async def test_a_deleted_record_propagates_without_an_error_log(self) -> None:
        proc, logger, _, _ = _make_processor()
        deleted = RecordDeletedError("rec-1")

        async def deleted_html(*_args: object, **_kwargs: object) -> AsyncGenerator[PipelineEvent, None]:
            raise deleted
            yield

        proc.process_html_document = deleted_html
        with pytest.raises(RecordDeletedError) as raised:
            await _collect(proc.process_gmail_message(
                "email.html", "rec-1", 1, "gmail", "org-1", b"<html>hi</html>", "vr-1"
            ))

        assert raised.value is deleted
        logger.error.assert_not_called()


# ===========================================================================
# Processor.process_pdf_with_pdf_plumber (lines 263-265)
# ===========================================================================


class TestProcessPdfWithPyMuPDF:
    """Tests for process_pdf_with_pdf_plumber."""

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """Should yield indexing_complete when record not found."""
        proc, _, gp, config = _make_processor()
        gp.get_document.side_effect = _record_gone

        with patch("app.events.processor.PDFPlumberOpenCVProcessor") as mock_proc:
            mock_instance = AsyncMock()
            mock_instance.parse_document = AsyncMock(return_value={})
            mock_instance.create_blocks = AsyncMock(return_value=MagicMock())
            mock_proc.return_value = mock_instance
            with pytest.raises(RecordDeletedError):
                await _collect(proc.process_pdf_with_pdf_plumber(
                    "test.pdf", "rec-1", b"pdfdata", "vr-1"
                ))

    @pytest.mark.asyncio
    async def test_success_path(self):
        """Should yield parsing_complete and indexing_complete."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        with patch("app.events.processor.PDFPlumberOpenCVProcessor") as mock_proc:
            mock_instance = AsyncMock()
            mock_instance.parse_document = AsyncMock(return_value={})
            mock_instance.create_blocks = AsyncMock(return_value=MagicMock())
            mock_proc.return_value = mock_instance
            with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
                mock_pipeline.return_value = AsyncMock()
                events = await _collect(proc.process_pdf_with_pdf_plumber(
                    "test.pdf", "rec-1", b"pdfdata", "vr-1"
                ))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"


# ===========================================================================
# Processor.process_pdf_with_docling (lines 290-291, 298-300, 315-317)
# ===========================================================================


class TestProcessPdfWithDocling:
    """Tests for process_pdf_with_docling."""

    @pytest.mark.asyncio
    async def test_docling_parse_fails(self):
        """A parse error from parse_pdf_batched propagates."""
        proc, _, gp, config = _make_processor()
        proc.docling_client.parse_pdf_batched = AsyncMock(side_effect=DoclingParseError("Docling could not parse the document", status_code=422, reason="parse_failed"))

        with pytest.raises(DoclingParseError):
            await _collect(proc.process_pdf_with_docling(
                "test.pdf", "rec-1", b"pdfdata", "vr-1"
            ))

    @pytest.mark.asyncio
    async def test_block_creation_fails(self):
        """Should yield docling_failed when local block construction fails."""
        proc, _, gp, config = _make_processor()
        proc.docling_client.parse_pdf_batched = AsyncMock(return_value=MagicMock())
        proc.docling_processor.create_blocks = AsyncMock(
            side_effect=Exception("block construction failed")
        )

        events = await _collect(proc.process_pdf_with_docling(
            "test.pdf", "rec-1", b"pdfdata", "vr-1"
        ))
        assert events[0].event == "parsing_complete"
        assert events[1].event == "docling_failed"

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """Should yield indexing_complete when record not found."""
        proc, _, gp, config = _make_processor()
        proc.docling_client.parse_pdf_batched = AsyncMock(return_value=MagicMock())
        proc.docling_processor.create_blocks = AsyncMock(return_value=MagicMock())
        gp.get_document.side_effect = _record_gone

        with pytest.raises(RecordDeletedError):
            await _collect(proc.process_pdf_with_docling(
                "test.pdf", "rec-1", b"pdfdata", "vr-1"
            ))

    @pytest.mark.asyncio
    async def test_success_path(self):
        """Should yield both events on success."""
        proc, _, gp, config = _make_processor()
        proc.docling_client.parse_pdf_batched = AsyncMock(return_value=MagicMock())
        proc.docling_processor.create_blocks = AsyncMock(return_value=MagicMock())
        gp.get_document.return_value = _base_record_dict()

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline, \
             patch.object(proc, "_create_transform_context", return_value=MagicMock()):
            mock_pipeline.return_value = AsyncMock()
            events = await _collect(proc.process_pdf_with_docling(
                "test.pdf", "rec-1", b"pdfdata", "vr-1"
            ))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"


# ===========================================================================
# Processor.process_doc_document (lines 587-600)
# ===========================================================================


class TestProcessDocDocument:
    """Tests for process_doc_document."""

    @pytest.mark.asyncio
    async def test_delegates_to_docx_processing(self):
        """Should convert doc to docx and process."""
        proc, _, gp, config = _make_processor()
        from app.config.constants.arangodb import ExtensionTypes

        mock_parser = MagicMock()
        mock_parser.convert_doc_to_docx_async = AsyncMock(return_value=b"docx_binary")
        proc.parsers[ExtensionTypes.DOC.value] = mock_parser

        async def mock_docx(*args, **kwargs):
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        proc.process_docx_document = mock_docx
        events = await _collect(proc.process_doc_document(
            "test.doc", "rec-1", 1, "upload", "org-1", b"doc_binary", "vr-1"
        ))
        assert events[0].event == "parsing_complete"
        mock_parser.convert_doc_to_docx_async.assert_awaited_once()


# ===========================================================================
# Processor.process_docx_document (lines 674-805)
# ===========================================================================


class TestProcessDocxDocument:
    """Tests for process_docx_document."""

    @pytest.mark.asyncio
    async def test_success(self):
        """Successful DOCX processing yields both events."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        mock_instance = AsyncMock()
        mock_instance.parse_document = AsyncMock(return_value=MagicMock())
        mock_instance.create_blocks = AsyncMock(return_value=MagicMock())
        proc.docling_processor = mock_instance
        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value = AsyncMock()
            events = await _collect(proc.process_docx_document(
                "test.docx", "rec-1", 1, "upload", "org-1", b"docx_binary", "vr-1"
            ))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """Should yield indexing_complete when record not found."""
        proc, _, gp, config = _make_processor()
        gp.get_document.side_effect = _record_gone

        mock_instance = AsyncMock()
        mock_instance.parse_document = AsyncMock(return_value=MagicMock())
        mock_instance.create_blocks = AsyncMock(return_value=MagicMock())
        proc.docling_processor = mock_instance
        with pytest.raises(RecordDeletedError):
            await _collect(proc.process_docx_document(
                "test.docx", "rec-1", 1, "upload", "org-1", b"docx_binary", "vr-1"
            ))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("record_name", "expected"),
        [
            ("report.docx", "report.docx"),
            ("Report.DOCX", "Report.DOCX"),
            ("legacy.doc", "legacy.doc.docx"),
            ("export.json", "export.json.docx"),
            ("untitled", "untitled.docx"),
        ],
    )
    async def test_docling_is_given_a_docx_name(self, record_name: str, expected: str) -> None:
        """Docling falls back to the extension, so a DOCX record must never reach it under another one."""
        proc, _, gp, _ = _make_processor()
        gp.get_document.side_effect = _record_gone

        mock_instance = AsyncMock()
        mock_instance.parse_document = AsyncMock(return_value=MagicMock())
        mock_instance.create_blocks = AsyncMock(return_value=MagicMock())
        proc.docling_processor = mock_instance
        with pytest.raises(RecordDeletedError):
            await _collect(proc.process_docx_document(
                record_name, "rec-1", 1, "upload", "org-1", b"docx_binary", "vr-1"
            ))

        mock_instance.parse_document.assert_awaited_once_with(expected, b"docx_binary")


# ===========================================================================
# Processor._enhance_tables_with_llm (lines 674-805)
# ===========================================================================


class TestEnhanceTablesWithLlm:
    """Tests for enhance_tables_with_llm."""

    @pytest.mark.asyncio
    async def test_no_table_groups(self):
        """Should return early when no TABLE block groups."""
        from app.models.blocks import BlocksContainer
        from app.utils.table_enrichment import enhance_tables_with_llm
        proc, _, gp, config = _make_processor()
        container = BlocksContainer(blocks=[], block_groups=[])
        await enhance_tables_with_llm(container, proc.config_service, proc.logger)
        # No error, just returns

    @pytest.mark.asyncio
    async def test_table_group_no_markdown(self):
        """Should skip table groups without table_markdown."""
        from app.models.blocks import BlockGroup, BlocksContainer, GroupType
        from app.utils.table_enrichment import enhance_tables_with_llm
        proc, _, gp, config = _make_processor()
        bg = BlockGroup(index=0, type=GroupType.TABLE, data=None)
        container = BlocksContainer(blocks=[], block_groups=[bg])

        with patch(
            "app.utils.table_enrichment.enrich_table_grid", new_callable=AsyncMock
        ) as mock_ts:
            await enhance_tables_with_llm(
                container, proc.config_service, proc.logger, llm=MagicMock()
            )
        mock_ts.assert_not_awaited()


# ===========================================================================
# Processor._mark_record (lines 1555-1584)
# ===========================================================================


class TestMarkRecord:
    """Tests for _mark_record."""

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """Should raise DocumentProcessingError when record not found."""
        from app.exceptions.indexing_exceptions import DocumentProcessingError
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = None

        with pytest.raises(DocumentProcessingError, match="Record not found"):
            await proc._mark_record("rec-1", ProgressStatus.EMPTY)

    @pytest.mark.asyncio
    async def test_update_failure_logs_and_returns(self):
        # Failed status writes are non-fatal: log a warning and return.
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict()
        gp.update_node.return_value = False

        with patch("app.events.processor.get_epoch_timestamp_in_ms", return_value=12345):
            await proc._mark_record("rec-1", ProgressStatus.EMPTY)

        proc.logger.warning.assert_called()
        assert "Failed to update indexing status" in proc.logger.warning.call_args.args[0]

    @pytest.mark.asyncio
    async def test_success(self):
        """Should update record status successfully."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict()
        gp.update_node.return_value = True

        with patch("app.events.processor.get_epoch_timestamp_in_ms", return_value=12345):
            await proc._mark_record("rec-1", ProgressStatus.EMPTY)

        gp.update_node.assert_awaited_once()


# ===========================================================================
# Processor.process_html_document (lines 1606-1657)
# ===========================================================================


class TestProcessHtmlDocumentExtended:
    """Extended tests for process_html_document."""

    @pytest.mark.asyncio
    async def test_success(self):
        """Should parse HTML and run IndexingPipeline."""
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        mock_html_parser = MagicMock()
        mock_html_parser.clean_html = MagicMock(side_effect=lambda x: x)
        mock_html_parser.replace_relative_image_urls.return_value = "<html>clean</html>"
        mock_html_parser.extract_and_replace_images = MagicMock(
            return_value=("<html>clean</html>", [])
        )
        mock_html_parser.parse_to_blocks = AsyncMock(return_value=MagicMock(blocks=[], block_groups=[]))
        proc.parsers[ExtensionTypes.HTML.value] = mock_html_parser

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value.apply = AsyncMock()
            events = await _collect(proc.process_html_document(
                "test.html", "rec-1", 1, "upload", "org-1", b"<html>test</html>", "vr-1"
            ))

        mock_html_parser.parse_to_blocks.assert_awaited_once()
        mock_pipeline.return_value.apply.assert_awaited_once()
        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """When record is missing from DB, the deletion is raised."""
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, gp, config = _make_processor()
        gp.get_document.side_effect = _record_gone

        mock_html_parser = MagicMock()
        mock_html_parser.clean_html = MagicMock(side_effect=lambda x: x)
        mock_html_parser.replace_relative_image_urls.return_value = "<html>test</html>"
        mock_html_parser.extract_and_replace_images = MagicMock(
            return_value=("<html>test</html>", [])
        )
        mock_html_parser.parse_to_blocks = AsyncMock(return_value=MagicMock(blocks=[], block_groups=[]))
        proc.parsers[ExtensionTypes.HTML.value] = mock_html_parser

        with pytest.raises(RecordDeletedError):
            await _collect(proc.process_html_document(
                "test.html", "rec-1", 1, "upload", "org-1", b"<html>test</html>", "vr-1"
            ))


# ===========================================================================
# Processor.process_mdx_document (lines 1673, 1684-1687)
# ===========================================================================


class TestProcessMdxDocument:
    """Tests for process_mdx_document."""

    @pytest.mark.asyncio
    async def test_delegates_to_md_processing(self):
        """Should convert MDX to MD and delegate."""
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, gp, config = _make_processor()

        mock_parser = MagicMock()
        mock_parser.convert_mdx_to_md.return_value = "# Converted markdown"
        proc.parsers[ExtensionTypes.MDX.value] = mock_parser

        async def mock_md(*args, **kwargs):
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        proc.process_md_document = mock_md
        events = await _collect(proc.process_mdx_document(
            "test.mdx", "rec-1", 1, "upload", "org-1", "mdx content", "vr-1"
        ))
        assert events[0].event == "parsing_complete"
        mock_parser.convert_mdx_to_md.assert_called_once()


# ===========================================================================
# Processor.process_md_document (lines 1705-1711, 1731-1734, 1739-1752)
# ===========================================================================


class TestProcessMdDocument:
    """Tests for process_md_document."""

    @pytest.mark.asyncio
    async def test_empty_markdown_marks_empty(self):
        """Empty markdown should mark record as EMPTY."""
        proc, _, gp, config = _make_processor()
        proc._mark_record = AsyncMock()

        # Use empty markdown
        events = await _collect(proc.process_md_document(
            "test.md", "rec-1", b"   ", "vr-1"
        ))

        proc._mark_record.assert_awaited_once()
        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """Should yield indexing_complete when record not found."""
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, gp, config = _make_processor()
        gp.get_document.side_effect = _record_gone

        mock_parser = MagicMock()
        mock_parser.extract_and_replace_images.return_value = ("# Content", [])
        mock_parser.parse_to_blocks = AsyncMock(return_value=MagicMock(blocks=[], block_groups=[]))
        proc.parsers[ExtensionTypes.MD.value] = mock_parser

        with pytest.raises(RecordDeletedError):
            await _collect(proc.process_md_document(
                "test.md", "rec-1", b"# Hello world", "vr-1"
            ))

    @pytest.mark.asyncio
    async def test_string_input(self):
        """Should handle string input (not bytes)."""
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        mock_parser = MagicMock()
        mock_parser.extract_and_replace_images.return_value = ("# Content", [])
        mock_parser.parse_to_blocks = AsyncMock(return_value=MagicMock(blocks=[], block_groups=[]))
        proc.parsers[ExtensionTypes.MD.value] = mock_parser

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value.apply = AsyncMock()
            events = await _collect(proc.process_md_document(
                "test.md", "rec-1", "# Hello world", "vr-1"
            ))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"


# ===========================================================================
# Processor.process_txt_document (lines 1768-1770)
# ===========================================================================


class TestProcessTxtDocument:
    """Tests for process_txt_document."""

    @pytest.mark.asyncio
    async def test_success_delegates_to_md(self):
        """Should decode and delegate to process_md_document."""
        proc, _, gp, config = _make_processor()

        async def mock_md(*args, **kwargs):
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        proc.process_md_document = mock_md
        events = await _collect(proc.process_txt_document(
            "test.txt", "rec-1", 1, "upload", "org-1",
            b"Hello text", "vr-1", "FILE", "KB", "UPLOAD"
        ))
        assert events[0].event == "parsing_complete"


# ===========================================================================
# Processor.process_pptx_document (lines 1865-1867)
# ===========================================================================


class TestProcessPptxDocument:
    """Tests for process_pptx_document."""

    @pytest.mark.asyncio
    async def test_success(self):
        """Successful PPTX processing yields both events."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        mock_instance = AsyncMock()
        mock_instance.parse_document = AsyncMock(return_value={})
        mock_instance.create_blocks = AsyncMock(return_value=MagicMock())
        proc.docling_processor = mock_instance
        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value = AsyncMock()
            events = await _collect(proc.process_pptx_document(
                "test.pptx", "rec-1", 1, "upload", "org-1", b"pptx_binary", "vr-1"
            ))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """Should yield indexing_complete when record not found."""
        proc, _, gp, config = _make_processor()
        gp.get_document.side_effect = _record_gone

        mock_instance = AsyncMock()
        mock_instance.parse_document = AsyncMock(return_value={})
        mock_instance.create_blocks = AsyncMock(return_value=MagicMock())
        proc.docling_processor = mock_instance
        with pytest.raises(RecordDeletedError):
            await _collect(proc.process_pptx_document(
                "test.pptx", "rec-1", 1, "upload", "org-1", b"pptx_binary", "vr-1"
            ))


# ===========================================================================
# Processor.process_excel_document (lines 1409-1423)
# ===========================================================================


class TestProcessExcelDocument:
    """Tests for process_excel_document."""

    @pytest.mark.asyncio
    async def test_empty_binary(self):
        """Empty binary should mark record as EMPTY."""
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, gp, config = _make_processor()
        proc._mark_record = AsyncMock()

        mock_parser = MagicMock()
        proc.parsers[ExtensionTypes.XLSX.value] = mock_parser

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {})
            events = await _collect(proc.process_excel_document(
                "test.xlsx", "rec-1", 1, "upload", "org-1", b"", "vr-1"
            ))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_success(self):
        """Successful Excel processing."""
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict()

        mock_parser = MagicMock()
        mock_parser.new_document_parser.return_value = mock_parser
        mock_parser.load_workbook_from_binary = MagicMock()
        mock_parser.create_blocks = AsyncMock(return_value=MagicMock())
        proc.parsers[ExtensionTypes.XLSX.value] = mock_parser

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {})
            with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
                mock_pipeline.return_value = AsyncMock()
                events = await _collect(proc.process_excel_document(
                    "test.xlsx", "rec-1", 1, "upload", "org-1", b"excel_data", "vr-1"
                ))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """Should yield indexing_complete when record not found."""
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, gp, config = _make_processor()
        gp.get_document.side_effect = _record_gone

        mock_parser = MagicMock()
        mock_parser.new_document_parser.return_value = mock_parser
        mock_parser.load_workbook_from_binary = MagicMock()
        mock_parser.create_blocks = AsyncMock(return_value=MagicMock())
        proc.parsers[ExtensionTypes.XLSX.value] = mock_parser

        with patch("app.events.processor.get_llm_for_role", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = (MagicMock(), {})
            with pytest.raises(RecordDeletedError):
                await _collect(proc.process_excel_document(
                    "test.xlsx", "rec-1", 1, "upload", "org-1", b"excel_data", "vr-1"
                ))


# ===========================================================================
# Processor.process_xls_document (lines 1445-1447)
# ===========================================================================


class TestProcessXlsDocument:
    """Tests for process_xls_document."""

    @pytest.mark.asyncio
    async def test_delegates_to_excel(self):
        """Should convert XLS to XLSX and delegate."""
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, gp, config = _make_processor()

        mock_xls_parser = MagicMock()
        mock_xls_parser.convert_xls_to_xlsx_async = AsyncMock(return_value=b"xlsx_binary")
        proc.parsers[ExtensionTypes.XLS.value] = mock_xls_parser

        async def mock_excel(*args, **kwargs):
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="rec-1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="rec-1"))

        proc.process_excel_document = mock_excel

        events = await _collect(proc.process_xls_document(
            "test.xls", "rec-1", 1, "upload", "org-1", b"xls_binary", "vr-1"
        ))
        assert events[0].event == "parsing_complete"
        mock_xls_parser.convert_xls_to_xlsx_async.assert_awaited_once()


# ===========================================================================
# Processor.process_blocks (lines 924-950)
# ===========================================================================


class TestProcessBlocks:
    """Tests for process_blocks."""

    @pytest.mark.asyncio
    async def test_bytes_input(self):
        """Should handle bytes input."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict()
        proc._process_blockgroups = AsyncMock(return_value=MagicMock(block_groups=[], blocks=[]))

        blocks_dict = '{"blocks": [], "block_groups": []}'

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value = AsyncMock()
            events = await _collect(proc.process_blocks(
                "test", "rec-1", 1, "upload", "org-1",
                blocks_dict.encode('utf-8'), "vr-1"
            ))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_dict_input(self):
        """Should handle dict input."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict()
        proc._process_blockgroups = AsyncMock(return_value=MagicMock(block_groups=[], blocks=[]))

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value = AsyncMock()
            events = await _collect(proc.process_blocks(
                "test", "rec-1", 1, "upload", "org-1",
                {"blocks": [], "block_groups": []}, "vr-1"
            ))

        assert events[0].event == "parsing_complete"
        assert events[1].event == "indexing_complete"

    @pytest.mark.asyncio
    async def test_invalid_type_raises(self):
        """Should raise for invalid blocks_data type."""
        proc, _, gp, config = _make_processor()

        with pytest.raises(ValueError, match="Invalid blocks_data type"):
            await _collect(proc.process_blocks(
                "test", "rec-1", 1, "upload", "org-1",
                12345, "vr-1"
            ))

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        """Should yield indexing_complete when record not found."""
        proc, _, gp, config = _make_processor()
        gp.get_document.side_effect = _record_gone
        proc._process_blockgroups = AsyncMock(return_value=MagicMock(block_groups=[], blocks=[]))

        with pytest.raises(RecordDeletedError):
            await _collect(proc.process_blocks(
                "test", "rec-1", 1, "upload", "org-1",
                '{"blocks": [], "block_groups": []}', "vr-1"
            ))


# ===========================================================================
# Processor._separate_block_groups_by_index (lines 888-909)
# ===========================================================================


class TestSeparateBlockGroupsByIndex:
    """Tests for _separate_block_groups_by_index."""

    def test_mixed_indices(self):
        """Should separate block groups by index presence."""
        proc, _, gp, config = _make_processor()

        bg_with = MagicMock()
        bg_with.index = 0
        bg_without = MagicMock()
        bg_without.index = None

        with_idx, without_idx = proc._separate_block_groups_by_index([bg_with, bg_without])
        assert len(with_idx) == 1
        assert len(without_idx) == 1

    def test_all_with_index(self):
        """All block groups have index."""
        proc, _, gp, config = _make_processor()

        bgs = []
        for i in range(3):
            bg = MagicMock()
            bg.index = i
            bgs.append(bg)
        with_idx, without_idx = proc._separate_block_groups_by_index(bgs)
        assert len(with_idx) == 3
        assert len(without_idx) == 0

    def test_all_without_index(self):
        """All block groups have None index."""
        proc, _, gp, config = _make_processor()

        bgs = [MagicMock(index=None), MagicMock(index=None)]
        with_idx, without_idx = proc._separate_block_groups_by_index(bgs)
        assert len(with_idx) == 0
        assert len(without_idx) == 2

    def test_empty_list(self):
        """Empty list returns two empty lists."""
        proc, _, gp, config = _make_processor()

        with_idx, without_idx = proc._separate_block_groups_by_index([])
        assert with_idx == []
        assert without_idx == []


# ===========================================================================
# Processor._enhance_tables_with_llm (lines 662-805)
# ===========================================================================


class TestEnhanceTablesWithLlmDetailed:
    """Tests for enhance_tables_with_llm."""

    @pytest.mark.asyncio
    async def test_no_table_groups_skips(self):
        """No TABLE block groups => returns immediately."""
        from app.models.blocks import BlockGroup, BlocksContainer, GroupType
        proc, _, _, _ = _make_processor()

        from app.utils.table_enrichment import enhance_tables_with_llm

        # Only non-TABLE groups
        bg = BlockGroup(index=0, type=GroupType.SHEET)
        container = BlocksContainer(blocks=[], block_groups=[bg])

        await enhance_tables_with_llm(container, proc.config_service, proc.logger)
        # Should not error

    @pytest.mark.asyncio
    async def test_table_group_no_markdown_skips(self):
        """TABLE group with no data rows is skipped (not counted as an attempt)."""
        from app.models.blocks import BlockGroup, BlocksContainer, GroupType
        from app.utils.table_enrichment import enhance_tables_with_llm
        proc, _, _, _ = _make_processor()

        bg = BlockGroup(index=0, type=GroupType.TABLE, data={"no_markdown": True})
        container = BlocksContainer(blocks=[], block_groups=[bg])

        stats = await enhance_tables_with_llm(
            container, proc.config_service, proc.logger, llm=MagicMock()
        )
        assert stats.attempted == 0
        proc.logger.warning.assert_not_called()

    @pytest.mark.asyncio
    async def test_table_group_llm_returns_none(self):
        """When the LLM call fails/returns nothing, the row degrades to simple text."""
        from app.models.blocks import (
            Block, BlockGroup, BlockGroupChildren, BlocksContainer,
            BlockType, DataFormat, GroupType,
        )
        from app.utils.table_enrichment import enhance_tables_with_llm
        proc, _, _, config = _make_processor()

        row_block = Block(
            index=0,
            type=BlockType.TABLE_ROW,
            format=DataFormat.JSON,
            data={"cells": ["a", "b"]},
        )
        bg = BlockGroup(index=0, type=GroupType.TABLE, data={"table_markdown": "| A | B |"})
        bg.children = BlockGroupChildren.from_indices(block_indices=[0])
        container = BlocksContainer(blocks=[row_block], block_groups=[bg])

        with patch(
            "app.utils.table_enrichment.enrich_table_grid", new_callable=AsyncMock
        ) as mock_grid:
            mock_grid.side_effect = RuntimeError("llm unavailable")
            await enhance_tables_with_llm(
                container, proc.config_service, proc.logger,
                llm=MagicMock(), fail_on_all_errors=False,
            )

        proc.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_table_group_enhancement_success(self):
        """Successful table enhancement with summary and headers."""
        from app.models.blocks import (
            Block, BlockGroup, BlockGroupChildren, BlocksContainer,
            BlockType, GroupType, DataFormat,
        )
        from app.utils.table_enrichment import TableEnrichmentResult, enhance_tables_with_llm
        proc, _, _, config = _make_processor()

        # Create a table row block
        row_block = Block(
            index=0,
            type=BlockType.TABLE_ROW,
            format=DataFormat.JSON,
            data={"cells": ["val1", "val2"]},
            parent_index=0,
        )

        # Create table group with children
        bg = BlockGroup(
            index=0,
            type=GroupType.TABLE,
            data={"table_markdown": "| A | B |\n| val1 | val2 |"},
        )
        bg.children = BlockGroupChildren.from_indices(block_indices=[0])

        container = BlocksContainer(blocks=[row_block], block_groups=[bg])

        result = TableEnrichmentResult(
            summary="This is a test table",
            headers=["Col_A", "Col_B"],
            header_row_count=0,
            descriptions=["Row 1: val1 is in Col_A, val2 is in Col_B"],
        )

        with patch(
            "app.utils.table_enrichment.enrich_table_grid",
            new_callable=AsyncMock,
            return_value=result,
        ):
            await enhance_tables_with_llm(
                container, proc.config_service, proc.logger, llm=MagicMock()
            )

        assert bg.data["table_summary"] == "This is a test table"
        assert bg.data["column_headers"] == ["Col_A", "Col_B"]

    @pytest.mark.asyncio
    async def test_table_group_exception_continues(self):
        """Exception in one table group doesn't stop others (only one attempted table

        failing wouldn't raise anyway - use two tables so partial failure vs. success
        is distinguishable and the record still isn't failed outright).
        """
        from app.models.blocks import (
            Block, BlockGroup, BlockGroupChildren, BlocksContainer,
            BlockType, DataFormat, GroupType, IndexRange,
        )
        from app.utils.table_enrichment import TableEnrichmentResult, enhance_tables_with_llm
        proc, _, _, config = _make_processor()

        row1 = Block(index=0, type=BlockType.TABLE_ROW, format=DataFormat.JSON, data={"cells": ["a"]})
        row2 = Block(index=1, type=BlockType.TABLE_ROW, format=DataFormat.JSON, data={"cells": ["b"]})

        bg1 = BlockGroup(index=0, type=GroupType.TABLE, data={"table_markdown": "| A |"})
        bg1.children = BlockGroupChildren.from_indices(block_indices=[0])
        bg2 = BlockGroup(index=1, type=GroupType.TABLE, data={"table_markdown": "| B |"})
        bg2.children = BlockGroupChildren.from_indices(block_indices=[1])
        container = BlocksContainer(blocks=[row1, row2], block_groups=[bg1, bg2])

        success_result = TableEnrichmentResult(
            summary="Summary", headers=["B"], header_row_count=0, descriptions=["d"]
        )

        with patch(
            "app.utils.table_enrichment.enrich_table_grid",
            new_callable=AsyncMock,
            side_effect=[RuntimeError("fail"), success_result],
        ):
            stats = await enhance_tables_with_llm(
                container, proc.config_service, proc.logger, llm=MagicMock()
            )

        # Per-table failures are caught and logged as a warning inside
        # _enhance_one_table, not surfaced as an exception to the gather - so the
        # second table's success still lands.
        proc.logger.warning.assert_called()
        assert stats.attempted == 2
        assert stats.succeeded == 1
        assert stats.failed == 1


# ===========================================================================
# Processor._process_blockgroup_images (lines 924-950)
# ===========================================================================


class TestProcessBlockgroupImages:
    """Tests for Processor._process_blockgroup_images."""

    @pytest.mark.asyncio
    async def test_no_parsers_returns_unmodified(self):
        """When md/image parsers not available, returns original markdown."""
        proc, _, _, _ = _make_processor()
        proc.parsers = {}  # no parsers

        md, caption_map = await proc._process_blockgroup_images("# Hello", 0, allow_remote_fetch=True)
        assert md == "# Hello"
        assert caption_map == {}

    @pytest.mark.asyncio
    async def test_with_images_extracted(self):
        """Images are extracted and converted to base64."""
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, _, _ = _make_processor()

        mock_md_parser = MagicMock()
        mock_md_parser.extract_and_replace_images.return_value = (
            "# Hello ![img](replaced)",
            [{"url": "http://example.com/img.png", "new_alt_text": "img"}],
        )

        mock_image_parser = MagicMock()
        mock_image_parser.urls_to_base64 = AsyncMock(return_value=["base64data"])

        proc.parsers = {
            ExtensionTypes.MD.value: mock_md_parser,
            ExtensionTypes.PNG.value: mock_image_parser,
        }

        md, caption_map = await proc._process_blockgroup_images("# Hello ![img](http://example.com/img.png)", 0, allow_remote_fetch=True)
        assert "img" in caption_map
        assert caption_map["img"] == "base64data"

    @pytest.mark.asyncio
    async def test_no_images_in_markdown(self):
        """Markdown with no images returns empty caption map."""
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, _, _ = _make_processor()

        mock_md_parser = MagicMock()
        mock_md_parser.extract_and_replace_images.return_value = ("# Hello", [])
        mock_image_parser = MagicMock()

        proc.parsers = {
            ExtensionTypes.MD.value: mock_md_parser,
            ExtensionTypes.PNG.value: mock_image_parser,
        }

        md, caption_map = await proc._process_blockgroup_images("# Hello", 0, allow_remote_fetch=True)
        assert caption_map == {}


# ===========================================================================
# Processor._process_single_blockgroup_html
# ===========================================================================


class TestProcessSingleBlockgroupHtml:
    """Tests for Processor._process_single_blockgroup_html."""

    @pytest.mark.asyncio
    async def test_no_html_data_raises(self):
        """Block group with no data raises ValueError."""
        proc, _, _, _ = _make_processor()
        bg = MagicMock(data=None, index=0)

        with pytest.raises(ValueError, match="no valid HTML data"):
            await proc._process_single_blockgroup_html(bg, "test.html", allow_remote_fetch=True)

    @pytest.mark.asyncio
    async def test_missing_html_parser_raises(self):
        """Missing HTML parser configuration raises ValueError."""
        proc, _, _, _ = _make_processor()
        proc.parsers = {}
        bg = MagicMock(data="<p>hi</p>", index=0)

        with pytest.raises(ValueError, match="HTML parser is not configured"):
            await proc._process_single_blockgroup_html(bg, "test.html", allow_remote_fetch=True)

    @pytest.mark.asyncio
    async def test_success_delegates_to_html_parser(self):
        """Successful processing cleans HTML and delegates to parse_to_blocks."""
        from app.config.constants.arangodb import ExtensionTypes

        proc, _, _, _ = _make_processor()
        bg = MagicMock(data="<p>Hello</p>", index=0)
        bg.configure_mock(name="page.html")

        html_parser = MagicMock()
        html_parser.clean_html.return_value = "<p>Hello</p>"
        html_parser.extract_and_replace_images.return_value = ("<p>Hello</p>", [])
        result_container = MagicMock()
        result_container.blocks = [MagicMock()]
        result_container.block_groups = []
        html_parser.parse_to_blocks = AsyncMock(return_value=result_container)
        proc.parsers = {ExtensionTypes.HTML.value: html_parser}

        new_bgs, new_blocks = await proc._process_single_blockgroup_html(
            bg, "fallback",
            allow_remote_fetch=True
        )

        assert len(new_blocks) == 1
        assert new_bgs == []
        html_parser.parse_to_blocks.assert_awaited_once_with(
            "<p>Hello</p>",
            caption_map=None,
            name="page.html",
        )


# ===========================================================================
# Processor._process_single_blockgroup
# ===========================================================================


class TestProcessSingleBlockgroup:
    """Tests for Processor._process_single_blockgroup."""

    @pytest.mark.asyncio
    async def test_no_markdown_data_raises(self):
        """Block group with no data raises ValueError."""
        proc, _, _, _ = _make_processor()

        bg = MagicMock()
        bg.data = None
        bg.index = 0

        with pytest.raises(ValueError, match="no valid markdown data"):
            await proc._process_single_blockgroup(
                bg, "test.md", MagicMock(),
                allow_remote_fetch=True
            )

    @pytest.mark.asyncio
    async def test_non_string_data_raises(self):
        """Block group with non-string data raises ValueError."""
        proc, _, _, _ = _make_processor()

        bg = MagicMock()
        bg.data = {"not": "a string"}
        bg.index = 0

        with pytest.raises(ValueError, match="no valid markdown data"):
            await proc._process_single_blockgroup(
                bg, "test.md", MagicMock(),
                allow_remote_fetch=True
            )

    @pytest.mark.asyncio
    async def test_success_delegates_to_md_parser(self):
        """Successful processing delegates to md_parser.parse_to_blocks with caption map."""
        proc, _, _, _ = _make_processor()
        proc._process_blockgroup_images = AsyncMock(
            return_value=("# Hello", {"Image_1": "data:image/png;base64,abc"})
        )

        bg = MagicMock()
        bg.data = "# Hello World"
        bg.index = 0
        bg.name = "test.md"

        result_container = MagicMock()
        result_container.blocks = [MagicMock()]
        result_container.block_groups = [MagicMock()]

        mock_md_parser = MagicMock()
        mock_md_parser.parse_to_blocks = AsyncMock(return_value=result_container)

        new_bgs, new_blocks = await proc._process_single_blockgroup(
            bg, "test.md", mock_md_parser,
            allow_remote_fetch=True
        )

        assert len(new_blocks) == 1
        assert len(new_bgs) == 1
        mock_md_parser.parse_to_blocks.assert_awaited_once_with(
            "# Hello",
            caption_map={"Image_1": "data:image/png;base64,abc"},
            name="test.md",
        )

    @pytest.mark.asyncio
    async def test_success_uses_record_name_when_block_group_name_missing(self):
        """Block group without name falls back to record_name for parser context."""
        proc, _, _, _ = _make_processor()
        proc._process_blockgroup_images = AsyncMock(return_value=("# Hello", {}))

        bg = MagicMock()
        bg.data = "# Hello World"
        bg.index = 0
        bg.name = None

        result_container = MagicMock()
        result_container.blocks = [MagicMock()]
        result_container.block_groups = []

        mock_md_parser = MagicMock()
        mock_md_parser.parse_to_blocks = AsyncMock(return_value=result_container)

        new_bgs, new_blocks = await proc._process_single_blockgroup(
            bg, "test_record", mock_md_parser,
            allow_remote_fetch=True
        )

        assert len(new_blocks) == 1
        assert new_bgs == []
        mock_md_parser.parse_to_blocks.assert_awaited_once_with(
            "# Hello",
            caption_map=None,
            name="test_record",
        )


# ===========================================================================
# Processor._calculate_index_shift_map (lines 1053-1083)
# ===========================================================================


class TestCalculateIndexShiftMap:
    """Tests for Processor._calculate_index_shift_map."""

    def test_no_processing_results(self):
        """No processing results means zero shift for all."""
        proc, _, _, _ = _make_processor()

        bg0 = MagicMock(index=0)
        bg1 = MagicMock(index=1)

        result = proc._calculate_index_shift_map([bg0, bg1], {})
        assert result == {0: 0, 1: 0}

    def test_with_processing_results(self):
        """Processing results add cumulative shifts."""
        proc, _, _, _ = _make_processor()

        bg0 = MagicMock(index=0)
        bg1 = MagicMock(index=1)
        bg2 = MagicMock(index=2)

        # bg0 produced 2 new block groups, bg1 produced 1
        processing_results = {
            0: ([MagicMock(), MagicMock()], []),
            1: ([MagicMock()], []),
        }

        result = proc._calculate_index_shift_map([bg0, bg1, bg2], processing_results)
        assert result[0] == 0  # no shift for first
        assert result[1] == 2  # shifted by 2 from bg0
        assert result[2] == 3  # shifted by 2+1 from bg0+bg1


# ===========================================================================
# Processor._build_updated_blocks_container (lines 1114-1275)
# ===========================================================================


class TestBuildUpdatedBlocksContainer:
    """Tests for Processor._build_updated_blocks_container."""

    def test_empty_inputs(self):
        """Empty inputs produce empty container."""
        from app.models.blocks import BlocksContainer
        proc, _, _, _ = _make_processor()

        container = BlocksContainer(blocks=[], block_groups=[])
        result = proc._build_updated_blocks_container(
            container, [], [], {}, {}, 0
        )
        assert len(result.blocks) == 0
        assert len(result.block_groups) == 0

    def test_unprocessed_blockgroups_with_existing_blocks(self):
        """Unprocessed block groups reassign existing block indices."""
        from app.models.blocks import Block, BlockGroup, BlocksContainer, GroupType, DataFormat
        proc, _, _, _ = _make_processor()

        # Block with parent_index=0
        block = Block(index=0, type="text", format=DataFormat.TXT, data="hello", parent_index=0)
        bg = BlockGroup(index=0, type=GroupType.TABLE, requires_processing=False)
        bg.children = None

        container = BlocksContainer(blocks=[block], block_groups=[bg])

        index_shift_map = {0: 0}

        result = proc._build_updated_blocks_container(
            container, [bg], [], {}, index_shift_map, 1
        )

        assert len(result.blocks) == 1
        assert len(result.block_groups) == 1
        assert result.blocks[0].parent_index == 0

    def test_processed_blockgroups_get_new_blocks(self):
        """Processed block groups get new blocks from docling."""
        from app.models.blocks import Block, BlockGroup, BlocksContainer, GroupType, DataFormat
        proc, _, _, _ = _make_processor()

        bg = BlockGroup(index=0, type=GroupType.TABLE, requires_processing=True)
        bg.children = None

        # Processing result: 1 new block group, 1 new block
        new_bg = BlockGroup(index=0, type=GroupType.TABLE)
        new_bg.parent_index = None
        new_bg.children = None
        new_block = Block(index=0, type="text", format=DataFormat.TXT, data="processed", parent_index=None)

        container = BlocksContainer(blocks=[], block_groups=[bg])
        processing_results = {0: ([new_bg], [new_block])}
        index_shift_map = {0: 0}

        result = proc._build_updated_blocks_container(
            container, [bg], [], processing_results, index_shift_map, 0
        )

        assert len(result.blocks) == 1
        assert len(result.block_groups) == 2  # original + new

    def test_without_index_appended(self):
        """Block groups without index are appended at end."""
        from app.models.blocks import BlockGroup, BlocksContainer, GroupType
        proc, _, _, _ = _make_processor()

        # BlockGroup with index=None (pydantic allows None for Optional[int])
        bg_no_idx = BlockGroup(type=GroupType.TABLE)
        bg_no_idx.index = None
        bg_no_idx.children = None

        container = BlocksContainer(blocks=[], block_groups=[])

        result = proc._build_updated_blocks_container(
            container, [], [bg_no_idx], {}, {}, 0
        )

        assert len(result.block_groups) == 1
        assert result.block_groups[0].index is None


# ===========================================================================
# Processor._process_blockgroups (lines 1302-1371)
# ===========================================================================


class TestProcessBlockgroups:
    """Tests for Processor._process_blockgroups."""

    @pytest.mark.asyncio
    async def test_empty_block_groups_returns_original(self):
        """No block groups => returns original container."""
        from app.models.blocks import BlocksContainer
        proc, _, _, _ = _make_processor()

        container = BlocksContainer(blocks=[], block_groups=[])
        result = await proc._process_blockgroups(container, "test", allow_remote_fetch=True)
        assert result is container

    @pytest.mark.asyncio
    async def test_no_processing_needed_returns_original(self):
        """Block groups exist but none need processing."""
        from app.models.blocks import BlockGroup, BlocksContainer, GroupType
        proc, _, _, _ = _make_processor()

        bg = BlockGroup(index=0, type=GroupType.TABLE, requires_processing=False)
        container = BlocksContainer(blocks=[], block_groups=[bg])

        result = await proc._process_blockgroups(container, "test", allow_remote_fetch=True)
        assert result is container

    @pytest.mark.asyncio
    async def test_processing_error_raises(self):
        """Error in blockgroup processing propagates."""
        from app.models.blocks import BlockGroup, BlocksContainer, GroupType
        from app.config.constants.arangodb import ExtensionTypes
        proc, _, _, _ = _make_processor()

        bg = BlockGroup(index=0, type=GroupType.TABLE, requires_processing=True, data="# markdown")
        container = BlocksContainer(blocks=[], block_groups=[bg])
        proc.parsers = {ExtensionTypes.MD.value: MagicMock()}

        proc._process_single_blockgroup = AsyncMock(
            side_effect=RuntimeError("parser error")
        )

        with pytest.raises(RuntimeError, match="parser error"):
            await proc._process_blockgroups(container, "test", allow_remote_fetch=True)

    @pytest.mark.asyncio
    async def test_missing_md_parser_raises(self):
        """Missing markdown parser configuration raises ValueError."""
        from app.models.blocks import BlockGroup, BlocksContainer, GroupType
        proc, _, _, _ = _make_processor()

        bg = BlockGroup(index=0, type=GroupType.TABLE, requires_processing=True, data="# markdown")
        container = BlocksContainer(blocks=[], block_groups=[bg])

        with pytest.raises(ValueError, match="Markdown parser is not configured"):
            await proc._process_blockgroups(container, "test", allow_remote_fetch=True)

    @pytest.mark.asyncio
    async def test_successful_processing(self):
        """Successful block group processing returns new container."""
        from app.models.blocks import Block, BlockGroup, BlocksContainer, GroupType, DataFormat
        proc, _, _, _ = _make_processor()
        from app.config.constants.arangodb import ExtensionTypes

        bg = BlockGroup(index=0, type=GroupType.TABLE, requires_processing=True, data="# markdown")
        container = BlocksContainer(blocks=[], block_groups=[bg])
        proc.parsers = {ExtensionTypes.MD.value: MagicMock()}

        new_block = Block(index=0, type="text", format=DataFormat.TXT, data="result", parent_index=None)
        new_bg = BlockGroup(index=0, type=GroupType.TABLE)
        new_bg.parent_index = None
        new_bg.children = None

        proc._process_single_blockgroup = AsyncMock(
            return_value=([new_bg], [new_block])
        )

        result = await proc._process_blockgroups(container, "test", allow_remote_fetch=True)

        assert len(result.blocks) >= 1
        assert len(result.block_groups) >= 1

    @pytest.mark.asyncio
    async def test_routes_html_format_to_html_processor(self):
        """BlockGroups with DataFormat.HTML use the HTML further-processing path."""
        from app.models.blocks import Block, BlockGroup, BlocksContainer, GroupType, DataFormat
        from app.config.constants.arangodb import ExtensionTypes

        proc, _, _, _ = _make_processor()
        bg = BlockGroup(
            index=0,
            type=GroupType.TEXT_SECTION,
            requires_processing=True,
            data="<p>hi</p>",
            format=DataFormat.HTML,
        )
        container = BlocksContainer(blocks=[], block_groups=[bg])
        proc.parsers = {
            ExtensionTypes.MD.value: MagicMock(),
            ExtensionTypes.HTML.value: MagicMock(),
        }

        new_block = Block(
            index=0, type="text", format=DataFormat.TXT, data="hi", parent_index=None
        )
        proc._process_single_blockgroup_html = AsyncMock(
            return_value=([], [new_block])
        )
        proc._process_single_blockgroup = AsyncMock()

        result = await proc._process_blockgroups(container, "test", allow_remote_fetch=True)

        proc._process_single_blockgroup_html.assert_awaited_once()
        proc._process_single_blockgroup.assert_not_awaited()
        assert len(result.blocks) >= 1


# ===========================================================================
# Processor.process_pdf_document_with_ocr (lines 323-585)
# ===========================================================================


class TestProcessPdfDocumentWithOcr:
    """Tests for Processor.process_pdf_document_with_ocr."""

    @pytest.mark.asyncio
    async def test_vlm_ocr_provider(self):
        """VLM OCR provider processes pages correctly."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="application/pdf")

        config.get_config = AsyncMock(return_value={
            "ocr": [{"provider": OCRProvider.VLM_OCR.value, "configuration": {}}],
            "llm": [],
        })

        with patch("app.events.processor.OCRHandler") as mock_handler_cls:
            mock_handler = AsyncMock()
            mock_handler.process_document.return_value = {
                "pages": [
                    {"page_number": 1, "markdown": "# Page 1 content"},
                ],
                "blocks": [],
                "tables": [],
            }
            mock_handler_cls.return_value = mock_handler

            mock_dp = AsyncMock()
            mock_dp.parse_document.return_value = MagicMock()
            mock_dp.create_blocks.return_value = MagicMock(
                blocks=[], block_groups=[]
            )
            proc.docling_processor = mock_dp

            with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
                mock_pipeline.return_value = AsyncMock()

                events = await _collect(
                    proc.process_pdf_document_with_ocr(
                        recordName="test.pdf",
                        recordId="rec-1",
                        version=1,
                        source="upload",
                        orgId="org-1",
                        pdf_binary=b"pdf",
                        virtual_record_id="vr-1",
                    )
                )

        assert any(e.event == "parsing_complete" for e in events)
        assert any(e.event == "indexing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_azure_di_provider(self):
        """VLM_OCR provider processes OCR correctly (AZURE_DI no longer has a separate handler path)."""
        from app.models.blocks import BlocksContainer
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="application/pdf")

        config.get_config = AsyncMock(return_value={
            "ocr": [{"provider": OCRProvider.VLM_OCR.value, "configuration": {}}],
            "llm": [],
        })

        with patch("app.events.processor.OCRHandler") as mock_handler_cls:
            mock_handler = AsyncMock()
            mock_handler.process_document.return_value = {
                "pages": [{"page_number": 1, "markdown": "# Content"}],
                "blocks": [],
                "tables": [],
            }
            mock_handler_cls.return_value = mock_handler

            mock_dp = AsyncMock()
            mock_dp.parse_document.return_value = MagicMock()
            mock_dp.create_blocks.return_value = BlocksContainer(blocks=[], block_groups=[])
            proc.docling_processor = mock_dp

            with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
                mock_pipeline.return_value = AsyncMock()

                events = await _collect(
                    proc.process_pdf_document_with_ocr(
                        recordName="test.pdf",
                        recordId="rec-1",
                        version=1,
                        source="upload",
                        orgId="org-1",
                        pdf_binary=b"pdf",
                        virtual_record_id="vr-1",
                    )
                )

        assert any(e.event == "parsing_complete" for e in events)
        assert any(e.event == "indexing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_no_handler_fallback_to_multimodal(self):
        """When no OCR handler configured, checks multimodal LLM fallback."""
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="application/pdf")

        config.get_config = AsyncMock(return_value={
            "ocr": [],
            "llm": [{"provider": "openai", "isMultimodal": True, "configuration": {"model": "gpt-4o"}}],
        })

        with patch("app.events.processor.is_multimodal_llm", return_value=True):
            with patch("app.events.processor.OCRHandler") as mock_handler_cls:
                mock_handler = AsyncMock()
                mock_handler.process_document.return_value = {
                    "pages": [{"page_number": 1, "markdown": "# Content"}],
                    "blocks": [],
                    "tables": [],
                }
                mock_handler_cls.return_value = mock_handler

                mock_dp = AsyncMock()
                mock_dp.parse_document.return_value = MagicMock()
                mock_dp.create_blocks.return_value = MagicMock(blocks=[], block_groups=[])
                proc.docling_processor = mock_dp

                with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
                    mock_pipeline.return_value = AsyncMock()

                    events = await _collect(
                        proc.process_pdf_document_with_ocr(
                            recordName="test.pdf",
                            recordId="rec-1",
                            version=1,
                            source="upload",
                            orgId="org-1",
                            pdf_binary=b"pdf",
                            virtual_record_id="vr-1",
                        )
                    )

        assert any(e.event == "parsing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_no_handler_no_multimodal_raises_indexing_error(self):
        """When no OCR config and no multimodal LLM, raises IndexingError with scanned PDF message."""
        from app.exceptions.indexing_exceptions import IndexingError
        from app.events.processor import SCANNED_PDF_NO_OCR_MESSAGE
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="application/pdf")

        config.get_config = AsyncMock(return_value={
            "ocr": [],
            "llm": [],
        })

        with patch("app.events.processor.is_multimodal_llm", return_value=False):
            with pytest.raises(IndexingError, match=SCANNED_PDF_NO_OCR_MESSAGE) as raised:
                await _collect(
                    proc.process_pdf_document_with_ocr(
                        recordName="test.pdf",
                        recordId="rec-1",
                        version=1,
                        source="upload",
                        orgId="org-1",
                        pdf_binary=b"pdf",
                        virtual_record_id="vr-1",
                    )
                )

        from app.services.messaging.error_classifier import (
            MessageErrorClassifier,
            MessageErrorType,
        )
        # A missing image-reading model is final: retrying cannot add one.
        assert MessageErrorClassifier.classify_by_exception(raised.value) == MessageErrorType.TERMINAL

    @pytest.mark.asyncio
    async def test_a_settings_store_that_does_not_answer_is_retried(self) -> None:
        """A store outage on the indexer's own OCR path is temporary, not a final content failure."""
        from app.exceptions.indexing_exceptions import (
            AISettingsUnavailableError,
            DocumentProcessingError,
        )
        from app.services.messaging.error_classifier import (
            MessageErrorClassifier,
            MessageErrorType,
        )
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="application/pdf")
        config.get_config = AsyncMock(side_effect=ConnectionError("etcd unreachable"))

        with pytest.raises(AISettingsUnavailableError) as raised:
            await _collect(
                proc.process_pdf_document_with_ocr(
                    recordName="test.pdf", recordId="rec-1", version=1, source="upload",
                    orgId="org-1", pdf_binary=b"pdf", virtual_record_id="vr-1",
                )
            )

        assert not isinstance(raised.value, DocumentProcessingError)
        assert isinstance(raised.value.__cause__, ConnectionError)
        assert MessageErrorClassifier.classify_by_exception(raised.value) == MessageErrorType.TRANSIENT
        assert config.get_config.await_args.kwargs.get("raise_on_error") is True

    @pytest.mark.asyncio
    async def test_settings_never_saved_read_as_no_ocr_model(self) -> None:
        """A read that finds no AI settings is the no-OCR case, not a crash on the missing key."""
        from app.events.processor import SCANNED_PDF_NO_OCR_MESSAGE
        from app.exceptions.indexing_exceptions import MultimodalModelNotConfiguredError
        from app.services.messaging.error_classifier import (
            MessageErrorClassifier,
            MessageErrorType,
        )
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="application/pdf")
        config.get_config = AsyncMock(return_value=None)

        with pytest.raises(MultimodalModelNotConfiguredError, match=SCANNED_PDF_NO_OCR_MESSAGE) as raised:
            await _collect(
                proc.process_pdf_document_with_ocr(
                    recordName="test.pdf", recordId="rec-1", version=1, source="upload",
                    orgId="org-1", pdf_binary=b"pdf", virtual_record_id="vr-1",
                )
            )

        # Final on the first try: retrying cannot add a model.
        assert MessageErrorClassifier.classify_by_exception(raised.value) == MessageErrorType.TERMINAL

    @pytest.mark.asyncio
    async def test_non_vlm_with_empty_blocks(self):
        """AzureDI provider is not yet supported; raises IndexingError."""
        from app.exceptions.indexing_exceptions import IndexingError
        from app.events.processor import SCANNED_PDF_NO_OCR_MESSAGE
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="application/pdf")

        config.get_config = AsyncMock(return_value={
            "ocr": [{"provider": OCRProvider.AZURE_DI.value, "configuration": {"endpoint": "https://test.azure.com", "apiKey": "key123"}}],
            "llm": [],
        })

        with pytest.raises(IndexingError, match=SCANNED_PDF_NO_OCR_MESSAGE):
            await _collect(
                proc.process_pdf_document_with_ocr(
                    recordName="test.pdf",
                    recordId="rec-1",
                    version=1,
                    source="upload",
                    orgId="org-1",
                    pdf_binary=b"pdf",
                    virtual_record_id="vr-1",
                )
            )

    @pytest.mark.asyncio
    async def test_vlm_ocr_with_pages_processes(self):
        """VLM OCR processes pages and yields correct events."""
        from app.models.blocks import BlocksContainer
        proc, _, gp, config = _make_processor()
        gp.get_document.return_value = _base_record_dict(mimeType="application/pdf")

        config.get_config = AsyncMock(return_value={
            "ocr": [{"provider": OCRProvider.VLM_OCR.value, "configuration": {}}],
            "llm": [],
        })

        with patch("app.events.processor.OCRHandler") as mock_handler_cls:
            mock_handler = AsyncMock()
            mock_handler.process_document = AsyncMock(return_value={
                "pages": [
                    {"page_number": 1, "markdown": "# Page 1 content"},
                ],
                "blocks": [],
                "tables": [],
            })
            mock_handler_cls.return_value = mock_handler

            mock_dp = AsyncMock()
            mock_dp.parse_document = AsyncMock(return_value=MagicMock())
            mock_dp.create_blocks = AsyncMock(return_value=BlocksContainer(
                blocks=[], block_groups=[]
            ))
            proc.docling_processor = mock_dp

            with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
                mock_pipeline.return_value = AsyncMock()

                events = await _collect(
                    proc.process_pdf_document_with_ocr(
                        recordName="test.pdf",
                        recordId="rec-1",
                        version=1,
                        source="upload",
                        orgId="org-1",
                        pdf_binary=b"pdf",
                        virtual_record_id="vr-1",
                    )
                )

        assert any(e.event == "parsing_complete" for e in events)
        assert any(e.event == "indexing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_record_not_found_yields_indexing_complete(self):
        """When record not found after VLM OCR, yields indexing_complete."""
        proc, _, gp, config = _make_processor()
        gp.get_document.side_effect = _record_gone

        config.get_config = AsyncMock(return_value={
            "ocr": [{"provider": OCRProvider.VLM_OCR.value, "configuration": {}}],
            "llm": [],
        })

        with patch("app.events.processor.OCRHandler") as mock_handler_cls:
            mock_handler = AsyncMock()
            mock_handler.process_document.return_value = {
                "pages": [],
                "blocks": [],
                "tables": [],
            }
            mock_handler_cls.return_value = mock_handler

            with pytest.raises(RecordDeletedError):
                await _collect(
                    proc.process_pdf_document_with_ocr(
                        recordName="test.pdf",
                        recordId="rec-1",
                        version=1,
                        source="upload",
                        orgId="org-1",
                        pdf_binary=b"pdf",
                        virtual_record_id="vr-1",
                    )
                )


# =============================================================================
# Merged from test_processor_coverage.py
# =============================================================================

log = logging.getLogger(__name__)
log.setLevel(logging.CRITICAL)


def _make_processor_cov(**overrides):
    from app.events.processor import Processor
    kwargs = {
        "logger": log,
        "config_service": AsyncMock(),
        "indexing_pipeline": MagicMock(),
        "graph_provider": AsyncMock(),
        "parsers": {},
        "document_extractor": MagicMock(),
        "sink_orchestrator": MagicMock(),
    }
    kwargs.update(overrides)
    with patch("app.events.processor.DoclingClient"), \
         patch("app.events.processor.DoclingProcessor"):
        proc = Processor(**kwargs)
    return proc


def _mock_record_dict(**overrides):
    base = {
        "_key": "r1",
        "orgId": "o1",
        "recordName": "test.md",
        "recordType": "FILE",
        "indexingStatus": "NOT_STARTED",
        "externalRecordId": "ext1",
        "connectorId": "c1",
        "mimeType": "text/plain",
        "createdAtTimestamp": 1000,
        "updatedAtTimestamp": 2000,
        "version": 1,
    }
    base.update(overrides)
    return base


async def _collect_events(async_gen):
    events = []
    async for ev in async_gen:
        events.append(ev)
    return events


# ===================================================================
# convert_record_dict_to_record
# ===================================================================


class TestConvertRecordDictToRecordCoverage:
    def test_basic_conversion(self):
        from app.events.processor import convert_record_dict_to_record
        record = convert_record_dict_to_record(_mock_record_dict())
        assert record.id == "r1"
        assert record.org_id == "o1"

    def test_unknown_connector_name(self):
        from app.events.processor import convert_record_dict_to_record
        record = convert_record_dict_to_record(
            _mock_record_dict(connectorName="unknown_connector_xyz")
        )
        # Should default to KNOWLEDGE_BASE
        assert record.connector_name is not None

    def test_no_connector_name(self):
        from app.events.processor import convert_record_dict_to_record
        d = _mock_record_dict()
        d.pop("connectorName", None)
        record = convert_record_dict_to_record(d)
        assert record.connector_name is not None

    def test_unknown_origin(self):
        from app.events.processor import convert_record_dict_to_record
        record = convert_record_dict_to_record(
            _mock_record_dict(origin="unknown_origin_xyz")
        )
        from app.config.constants.arangodb import OriginTypes
        assert record.origin == OriginTypes.UPLOAD

    def test_id_from_id_field(self):
        from app.events.processor import convert_record_dict_to_record
        d = _mock_record_dict()
        d.pop("_key")
        d["id"] = "id-from-id-field"
        record = convert_record_dict_to_record(d)
        assert record.id == "id-from-id-field"


# ===================================================================
# process_image
# ===================================================================


class TestProcessImageCoverage:
    @pytest.mark.asyncio
    async def test_no_content_raises(self):
        proc = _make_processor_cov()
        with pytest.raises(Exception, match="No image data"):
            async for _ in proc.process_image("r1", None, "vr1"):
                pass

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        proc = _make_processor_cov()
        proc.graph_provider.get_document = AsyncMock(side_effect=_record_gone)

        with pytest.raises(RecordDeletedError):
            await _collect_events(
                proc.process_image("r1", b"image_data", "vr1")
            )


# ===================================================================
# process_pdf_with_pdf_plumber
# ===================================================================


class TestProcessPdfWithPyMuPDFCoverage:
    @pytest.mark.asyncio
    async def test_record_not_found(self):
        proc = _make_processor_cov()

        with patch("app.events.processor.PDFPlumberOpenCVProcessor") as mock_proc:
            mock_instance = AsyncMock()
            mock_instance.parse_document = AsyncMock(return_value=MagicMock())
            mock_instance.create_blocks = AsyncMock(return_value=MagicMock())
            mock_proc.return_value = mock_instance

            proc.graph_provider.get_document = AsyncMock(side_effect=_record_gone)

            with pytest.raises(RecordDeletedError):
                await _collect_events(
                    proc.process_pdf_with_pdf_plumber("test.pdf", "r1", b"pdf_data", "vr1")
                )

    @pytest.mark.asyncio
    async def test_success(self):
        proc = _make_processor_cov()

        with patch("app.events.processor.PDFPlumberOpenCVProcessor") as mock_proc:
            mock_instance = AsyncMock()
            mock_instance.parse_document = AsyncMock(return_value=MagicMock())
            mock_instance.create_blocks = AsyncMock(return_value=MagicMock())
            mock_proc.return_value = mock_instance

            proc.graph_provider.get_document = AsyncMock(return_value=_mock_record_dict())

            with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
                mock_pipeline.return_value.apply = AsyncMock()
                events = await _collect_events(
                    proc.process_pdf_with_pdf_plumber("test.pdf", "r1", b"pdf_data", "vr1")
                )

            assert any(e.event == "parsing_complete" for e in events)
            assert any(e.event == "indexing_complete" for e in events)


# ===================================================================
# process_pdf_with_docling
# ===================================================================


class TestProcessPdfWithDoclingCoverage:
    @pytest.mark.asyncio
    async def test_parse_failure(self):
        proc = _make_processor_cov()
        proc.docling_client = AsyncMock()
        proc.docling_client.parse_pdf_batched = AsyncMock(side_effect=DoclingParseError("Docling could not parse the document", status_code=422, reason="parse_failed"))

        with pytest.raises(DoclingParseError):
            await _collect_events(
                proc.process_pdf_with_docling("test.pdf", "r1", b"pdf", "vr1")
            )

    @pytest.mark.asyncio
    async def test_blocks_failure(self):
        """Should yield docling_failed when local block construction fails."""
        proc = _make_processor_cov()
        proc.docling_client = AsyncMock()
        proc.docling_client.parse_pdf_batched = AsyncMock(return_value=MagicMock())
        proc.docling_processor.create_blocks = AsyncMock(
            side_effect=Exception("block construction failed")
        )

        events = await _collect_events(
            proc.process_pdf_with_docling("test.pdf", "r1", b"pdf", "vr1")
        )
        assert any(e.event == "docling_failed" for e in events)

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        proc = _make_processor_cov()
        proc.docling_client = AsyncMock()
        proc.docling_client.parse_pdf_batched = AsyncMock(return_value=MagicMock())
        proc.docling_processor = AsyncMock()
        proc.docling_processor.create_blocks = AsyncMock(return_value=MagicMock())
        proc.graph_provider.get_document = AsyncMock(side_effect=_record_gone)

        with pytest.raises(RecordDeletedError):
            await _collect_events(
                proc.process_pdf_with_docling("test.pdf", "r1", b"pdf", "vr1")
            )


# ===================================================================
# process_docx_document
# ===================================================================


class TestProcessDocxDocumentCoverage:
    @pytest.mark.asyncio
    async def test_record_not_found(self):
        proc = _make_processor_cov()

        mock_instance = AsyncMock()
        mock_instance.parse_document = AsyncMock(return_value=MagicMock())
        mock_instance.create_blocks = AsyncMock(return_value=MagicMock())
        proc.docling_processor = mock_instance

        proc.graph_provider.get_document = AsyncMock(side_effect=_record_gone)

        with pytest.raises(RecordDeletedError):
            await _collect_events(
                proc.process_docx_document("test.docx", "r1", 1, "upload", "o1", b"docx", "vr1")
            )


# ===================================================================
# _enhance_tables_with_llm
# ===================================================================


class TestEnhanceTablesWithLLM:
    @pytest.mark.asyncio
    async def test_no_table_groups(self):
        """No TABLE block groups => returns early."""
        proc = _make_processor_cov()
        from app.models.blocks import BlocksContainer
        from app.utils.table_enrichment import enhance_tables_with_llm
        bc = BlocksContainer(blocks=[], block_groups=[])
        # Should not raise
        await enhance_tables_with_llm(bc, proc.config_service, proc.logger)

    @pytest.mark.asyncio
    async def test_table_group_no_markdown(self):
        """Table group without table_markdown in data => skipped."""
        proc = _make_processor_cov()
        from app.models.blocks import BlockGroup, BlocksContainer, GroupType
        from app.utils.table_enrichment import enhance_tables_with_llm
        bg = BlockGroup(index=0, type=GroupType.TABLE, data={})
        bc = BlocksContainer(blocks=[], block_groups=[bg])
        await enhance_tables_with_llm(
            bc, proc.config_service, proc.logger, llm=MagicMock()
        )

    @pytest.mark.asyncio
    async def test_table_group_no_llm_response(self):
        """enrich_table_grid failing on the only table degrades rather than raising

        (fail_on_all_errors defaults True, but with a single table that means the
        whole call would raise - pass fail_on_all_errors=False to instead assert the
        per-table degrade behavior)."""
        proc = _make_processor_cov()
        from app.models.blocks import (
            Block, BlockGroup, BlockGroupChildren, BlocksContainer,
            BlockType, DataFormat, GroupType,
        )
        from app.utils.table_enrichment import enhance_tables_with_llm

        row = Block(index=0, type=BlockType.TABLE_ROW, format=DataFormat.JSON, data={"cells": ["a", "b"]})
        bg = BlockGroup(index=0, type=GroupType.TABLE, data={"table_markdown": "| a | b |"})
        bg.children = BlockGroupChildren.from_indices(block_indices=[0])
        bc = BlocksContainer(blocks=[row], block_groups=[bg])

        with patch(
            "app.utils.table_enrichment.enrich_table_grid", new_callable=AsyncMock
        ) as mock_fn:
            mock_fn.return_value = None
            mock_fn.side_effect = RuntimeError("no llm response")
            await enhance_tables_with_llm(
                bc, proc.config_service, proc.logger,
                llm=MagicMock(), fail_on_all_errors=False,
            )


# ===================================================================
# _separate_block_groups_by_index
# ===================================================================


class TestSeparateBlockGroupsByIndexCoverage:
    def test_separates_correctly(self):
        proc = _make_processor_cov()
        # Use MagicMock since BlockGroup.index doesn't allow None in pydantic
        bg1 = MagicMock(index=0)
        bg2 = MagicMock(index=None)
        bg3 = MagicMock(index=2)

        with_idx, without_idx = proc._separate_block_groups_by_index([bg1, bg2, bg3])
        assert len(with_idx) == 2
        assert len(without_idx) == 1


# ===================================================================
# process_blocks
# ===================================================================


class TestProcessBlocksCoverage:
    @pytest.mark.asyncio
    async def test_bytes_input(self):
        proc = _make_processor_cov()
        proc.graph_provider.get_document = AsyncMock(return_value=_mock_record_dict())

        blocks_dict = {"blocks": [], "block_groups": []}
        blocks_bytes = bytes(str(blocks_dict).replace("'", '"'), "utf-8")

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value.apply = AsyncMock()
            with patch.object(proc, "_process_blockgroups", new_callable=AsyncMock) as mock_pd:
                from app.models.blocks import BlocksContainer
                mock_pd.return_value = BlocksContainer(blocks=[], block_groups=[])
                with patch("app.events.processor.enhance_tables_with_llm", new_callable=AsyncMock):
                    events = await _collect_events(
                        proc.process_blocks("test", "r1", 1, "upload", "o1", blocks_bytes, "vr1")
                    )

        assert any(e.event == "parsing_complete" for e in events)
        assert any(e.event == "indexing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_dict_input(self):
        proc = _make_processor_cov()
        proc.graph_provider.get_document = AsyncMock(return_value=_mock_record_dict())

        blocks_dict = {"blocks": [], "block_groups": []}

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value.apply = AsyncMock()
            with patch.object(proc, "_process_blockgroups", new_callable=AsyncMock) as mock_pd:
                from app.models.blocks import BlocksContainer
                mock_pd.return_value = BlocksContainer(blocks=[], block_groups=[])
                with patch("app.events.processor.enhance_tables_with_llm", new_callable=AsyncMock):
                    events = await _collect_events(
                        proc.process_blocks("test", "r1", 1, "upload", "o1", blocks_dict, "vr1")
                    )

        assert any(e.event == "indexing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_invalid_type_raises(self):
        proc = _make_processor_cov()
        with pytest.raises(ValueError, match="Invalid blocks_data type"):
            async for _ in proc.process_blocks("test", "r1", 1, "upload", "o1", 12345, "vr1"):
                pass

    @pytest.mark.asyncio
    async def test_record_not_found(self):
        proc = _make_processor_cov()
        proc.graph_provider.get_document = AsyncMock(side_effect=_record_gone)

        blocks_dict = {"blocks": [], "block_groups": []}

        with patch.object(proc, "_process_blockgroups", new_callable=AsyncMock) as mock_pd:
            from app.models.blocks import BlocksContainer
            mock_pd.return_value = BlocksContainer(blocks=[], block_groups=[])
            with patch("app.events.processor.enhance_tables_with_llm", new_callable=AsyncMock):
                with pytest.raises(RecordDeletedError):
                    await _collect_events(
                        proc.process_blocks("test", "r1", 1, "upload", "o1", blocks_dict, "vr1")
                    )


# ===================================================================
# process_gmail_message
# ===================================================================


class TestProcessGmailMessageCoverage:
    @pytest.mark.asyncio
    async def test_delegates_to_html(self):
        proc = _make_processor_cov()

        async def _fake_html(*args, **kwargs):
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="r1"))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="r1"))

        proc.process_html_document = _fake_html

        events = await _collect_events(
            proc.process_gmail_message("msg", "r1", 1, "gmail", "o1", b"<p>Hello</p>", "vr1")
        )
        assert any(e.event == "parsing_complete" for e in events)


# ===========================================================================
# Processor.process_sql_structured_data
# ===========================================================================


class TestProcessSqlStructuredData:
    """Tests for Processor.process_sql_structured_data."""

    @pytest.mark.asyncio
    async def test_sql_table_success(self):
        """SQL_TABLE data is parsed and indexed successfully."""
        from app.models.blocks import Block, BlockGroup, BlocksContainer, BlockType, DataFormat, GroupType

        mock_parser = MagicMock()
        mock_parser.parse_stream.return_value = BlocksContainer(
            blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="row data")],
            block_groups=[BlockGroup(index=0, type=GroupType.TABLE)],
        )
        proc = _make_processor_cov()
        proc.parsers = {"sql_table": mock_parser}

        proc.graph_provider.get_document = AsyncMock(
            return_value=_mock_record_dict(recordName="users_table")
        )

        with patch("app.events.processor.IndexingPipeline") as MockPipeline, \
             patch("app.events.processor.TransformContext"):
            MockPipeline.return_value.apply = AsyncMock()

            events = await _collect_events(
                proc.process_sql_structured_data(
                    "users_table", "r1", b'{"columns": []}', "vr1",
                    record_type="SQL_TABLE", event_type="newRecord"
                )
            )

        assert any(e.event == "parsing_complete" for e in events)
        assert any(e.event == "indexing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_sql_view_success(self):
        """SQL_VIEW data is parsed and indexed successfully."""
        from app.models.blocks import Block, BlockGroup, BlocksContainer, BlockType, DataFormat, GroupType

        mock_parser = MagicMock()
        mock_parser.parse_stream.return_value = BlocksContainer(
            blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="view data")],
            block_groups=[BlockGroup(index=0, type=GroupType.TABLE)],
        )
        proc = _make_processor_cov()
        proc.parsers = {"sql_view": mock_parser}

        proc.graph_provider.get_document = AsyncMock(
            return_value=_mock_record_dict(recordName="active_users_view")
        )

        with patch("app.events.processor.IndexingPipeline") as MockPipeline, \
             patch("app.events.processor.TransformContext"):
            MockPipeline.return_value.apply = AsyncMock()

            events = await _collect_events(
                proc.process_sql_structured_data(
                    "active_users_view", "r1", b'{"columns": []}', "vr1",
                    record_type="SQL_VIEW", event_type="newRecord"
                )
            )

        assert any(e.event == "parsing_complete" for e in events)
        assert any(e.event == "indexing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_unknown_record_type_marks_failed(self):
        """Unknown record_type marks record as FAILED and yields both events."""
        proc = _make_processor_cov()
        proc.graph_provider.batch_update_nodes = AsyncMock(return_value=True)
        proc.graph_provider.get_document = AsyncMock(return_value=_mock_record_dict())

        events = await _collect_events(
            proc.process_sql_structured_data(
                "table1", "r1", b'{}', "vr1",
                record_type="UNKNOWN_TYPE"
            )
        )

        assert any(e.event == "parsing_complete" for e in events)
        assert any(e.event == "indexing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_no_parser_found_marks_failed(self):
        """When parser is not registered, marks record as FAILED."""
        proc = _make_processor_cov()
        proc.parsers = {}  # No parsers
        proc.graph_provider.batch_update_nodes = AsyncMock(return_value=True)
        proc.graph_provider.get_document = AsyncMock(return_value=_mock_record_dict())

        events = await _collect_events(
            proc.process_sql_structured_data(
                "table1", "r1", b'{}', "vr1",
                record_type="SQL_TABLE"
            )
        )

        assert any(e.event == "parsing_complete" for e in events)
        assert any(e.event == "indexing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_empty_blocks_marks_empty(self):
        """When parser returns empty blocks, marks record as EMPTY."""
        from app.models.blocks import BlocksContainer

        mock_parser = MagicMock()
        mock_parser.parse_stream.return_value = BlocksContainer(blocks=[], block_groups=[])
        proc = _make_processor_cov()
        proc.parsers = {"sql_table": mock_parser}
        proc.graph_provider.batch_update_nodes = AsyncMock(return_value=True)
        proc.graph_provider.get_document = AsyncMock(return_value=_mock_record_dict())

        events = await _collect_events(
            proc.process_sql_structured_data(
                "empty_table", "r1", b'{}', "vr1",
                record_type="SQL_TABLE"
            )
        )

        assert any(e.event == "parsing_complete" for e in events)
        assert any(e.event == "indexing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_a_deleted_record_raises_record_deleted(self):
        from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat

        mock_parser = MagicMock()
        mock_parser.parse_stream.return_value = BlocksContainer(
            blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="data")],
            block_groups=[],
        )
        proc = _make_processor_cov()
        proc.parsers = {"sql_table": mock_parser}
        proc.graph_provider.get_document = AsyncMock(side_effect=_record_gone)

        with pytest.raises(RecordDeletedError):
            await _collect_events(
                proc.process_sql_structured_data(
                    "table1", "r1", b'{}', "vr1",
                    record_type="SQL_TABLE"
                )
            )

    @pytest.mark.asyncio
    async def test_string_json_content_converted_to_bytes(self):
        """String json_content is encoded to bytes for the stream."""
        from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat

        mock_parser = MagicMock()
        mock_parser.parse_stream.return_value = BlocksContainer(
            blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="data")],
            block_groups=[],
        )
        proc = _make_processor_cov()
        proc.parsers = {"sql_table": mock_parser}
        proc.graph_provider.batch_update_nodes = AsyncMock(return_value=True)
        proc.graph_provider.get_document = AsyncMock(return_value=_mock_record_dict())

        with patch("app.events.processor.IndexingPipeline") as MockPipeline, \
             patch("app.events.processor.TransformContext"):
            MockPipeline.return_value.apply = AsyncMock()

            # Pass string instead of bytes - should not raise
            events = await _collect_events(
                proc.process_sql_structured_data(
                    "table1", "r1", '{"columns": []}', "vr1",
                    record_type="SQL_TABLE"
                )
            )

        assert any(e.event == "parsing_complete" for e in events)

    @pytest.mark.asyncio
    async def test_exception_propagated(self):
        """Exceptions during processing propagate wrapped in DocumentProcessingError."""
        mock_parser = MagicMock()
        mock_parser.parse_stream.side_effect = RuntimeError("parse failed")
        proc = _make_processor_cov()
        proc.parsers = {"sql_table": mock_parser}

        with pytest.raises(DocumentProcessingError, match="parse failed"):
            await _collect_events(
                proc.process_sql_structured_data(
                    "table1", "r1", b'{}', "vr1",
                    record_type="SQL_TABLE"
                )
            )

# ===========================================================================
# project_code_blocks_to_graph / process_code_document — failure propagation
# ===========================================================================


class TestProjectCodeBlocksToGraph:
    """Swallowing is the default because the blocks are already searchable and
    the edge pass can be re-run; a caller that has not yet marked the record
    COMPLETED must opt in to the raise, or the edge builder resolves the repo
    against a symbol table this file is missing from."""

    @staticmethod
    def _kwargs(**overrides: object) -> dict:
        base = {
            "record_id": "rec-1", "org_id": "org-1", "record_group_id": "repo-1",
            "connector_id": "conn-1", "record_name": "a.py", "file_path": "src/a.py",
            "language": "python", "block_containers": MagicMock(blocks=[MagicMock()], block_groups=[]),
        }
        base.update(overrides)
        return base

    @pytest.mark.asyncio
    async def test_a_failed_write_is_swallowed_by_default(self) -> None:
        proc, logger, _, _ = _make_processor()
        with patch("app.events.processor.write_code_file_blocks_to_graph",
                   AsyncMock(side_effect=RuntimeError("graph down"))):
            assert await proc.project_code_blocks_to_graph(**self._kwargs()) is None
        assert logger.error.called

    @pytest.mark.asyncio
    @pytest.mark.parametrize("given", [{"block_containers": plain_text_to_blocks("x = 1")}, {"block_containers": None, "content": b"x = 1"}])
    async def test_a_file_its_code_reader_gave_up_on_leaves_no_symbols(self, given: dict) -> None:
        proc, _, _, _ = _make_processor()
        proc._drop_code_blocks = AsyncMock()
        proc.parsers = {"code": MagicMock(parse_to_blocks_off_loop=AsyncMock(return_value=None))}
        with patch("app.events.processor.write_code_file_blocks_to_graph", AsyncMock()) as write:
            await proc.project_code_blocks_to_graph(**self._kwargs(**given))
        write.assert_not_awaited()
        proc._drop_code_blocks.assert_awaited_once_with("rec-1")

    @pytest.mark.asyncio
    async def test_a_failed_write_raises_when_asked(self) -> None:
        proc, _, _, _ = _make_processor()
        with patch("app.events.processor.write_code_file_blocks_to_graph",
                   AsyncMock(side_effect=RuntimeError("graph down"))), \
             pytest.raises(RuntimeError, match="graph down"):
            await proc.project_code_blocks_to_graph(**self._kwargs(propagate_failure=True))

    @pytest.mark.asyncio
    async def test_disabled_code_graph_projects_nothing(self, monkeypatch) -> None:
        from app.modules.code_graph import enabled
        monkeypatch.setattr(enabled, "CODE_GRAPH_ENABLED", False)
        proc, _, _, _ = _make_processor()
        with patch("app.events.processor.write_code_file_blocks_to_graph", AsyncMock()) as write:
            await proc.project_code_blocks_to_graph(**self._kwargs(propagate_failure=True))
        write.assert_not_awaited()


class TestProcessCodeDocumentProjection:
    @pytest.mark.asyncio
    async def test_a_failed_projection_stops_the_record_before_indexing(self) -> None:
        """The in-process pipeline marks the record COMPLETED inside
        `IndexingPipeline.apply`, so the projection ahead of it has to raise."""
        from unittest.mock import create_autospec

        proc, _, graph_provider, _ = _make_processor()
        graph_provider.get_document = AsyncMock(return_value=_base_record_dict(
            recordName="a.py", recordGroupId="repo-1", mimeType="text/x-python",
        ))
        parsed = MagicMock(blocks=[MagicMock()], block_groups=[])
        proc.parsers["code"] = MagicMock(parse_to_blocks_off_loop=AsyncMock(return_value=parsed))
        proc.project_code_blocks_to_graph = create_autospec(
            Processor, instance=True
        ).project_code_blocks_to_graph
        proc.project_code_blocks_to_graph.side_effect = RuntimeError("graph down")
        proc._create_transform_context = MagicMock()

        with pytest.raises(DocumentProcessingError, match="graph down"):
            await _collect(proc.process_code_document(
                recordName="a.py", recordId="rec-1", code_binary=b"x = 1\n",
                virtual_record_id="v-1", file_path="src/a.py",
            ))

        kwargs = proc.project_code_blocks_to_graph.await_args.kwargs
        assert kwargs["propagate_failure"] is True
        assert kwargs["file_path"] == "src/a.py"
        proc._create_transform_context.assert_not_called()


# ===========================================================================
# A record deleted while it is being indexed
# ===========================================================================


def _md_run(proc: Processor) -> AsyncGenerator[PipelineEvent, None]:
    parser = MagicMock()
    parser.extract_and_replace_images.return_value = ("# Hello", [])
    parser.parse_to_blocks = AsyncMock(return_value=MagicMock(blocks=[], block_groups=[]))
    proc.parsers["md"] = parser
    return proc.process_md_document(
        recordName="test.md", recordId="rec-1", md_binary=b"# Hello", virtual_record_id="vr-1",
    )


def _html_run(proc: Processor) -> AsyncGenerator[PipelineEvent, None]:
    parser = MagicMock()
    parser.clean_html = MagicMock(side_effect=lambda x: x)
    parser.replace_relative_image_urls = MagicMock(return_value="<p>Test</p>")
    parser.extract_and_replace_images = MagicMock(return_value=("<p>Test</p>", []))
    parser.parse_to_blocks = AsyncMock(return_value=MagicMock(blocks=[], block_groups=[]))
    proc.parsers["html"] = parser
    return proc.process_html_document(
        recordName="test.html", recordId="rec-1", version=1, source="upload", orgId="org-1",
        html_binary=b"<p>Test</p>", virtual_record_id="vr-1",
    )


def _code_run(proc: Processor) -> AsyncGenerator[PipelineEvent, None]:
    return proc.process_code_document(
        recordName="a.py", recordId="rec-1", code_binary=b"x = 1", virtual_record_id="vr-1",
    )


def _structured_run(proc: Processor) -> AsyncGenerator[PipelineEvent, None]:
    parser = MagicMock()
    parser.parse = AsyncMock(return_value=MagicMock(block_container=MagicMock(blocks=[MagicMock()], block_groups=[])))
    proc.parsers["json"] = parser
    return proc.process_structured_document(
        recordName="a.json", recordId="rec-1", file_content=b"{}", virtual_record_id="vr-1", extension="json",
    )


class TestRecordDeletedMidIndexing:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("run", [_md_run, _html_run])
    async def test_the_deletion_propagates_unchanged_and_unlogged(self, run: Callable) -> None:
        proc, logger, gp, _ = _make_processor()
        gp.get_document.return_value = _base_record_dict()
        deleted = RecordDeletedError("rec-1")

        with patch("app.events.processor.IndexingPipeline") as mock_pipeline:
            mock_pipeline.return_value.apply = AsyncMock(side_effect=deleted)
            with pytest.raises(RecordDeletedError) as raised:
                await _collect(run(proc))

        assert raised.value is deleted
        logger.error.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("run", [_md_run, _code_run, _structured_run])
    async def test_a_record_gone_before_indexing_raises_record_deleted(self, run: Callable) -> None:
        proc, logger, gp, _ = _make_processor()
        gp.get_document.side_effect = _record_gone

        with pytest.raises(RecordDeletedError):
            await _collect(run(proc))

        logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_unreadable_graph_is_a_failure_not_a_deletion(self) -> None:
        proc, _, gp, _ = _make_processor()
        gp.get_document.side_effect = ConnectionError("graph down")

        with pytest.raises(DocumentProcessingError) as raised:
            await _collect(_md_run(proc))

        assert isinstance(raised.value.__cause__, ConnectionError)
