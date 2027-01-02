import asyncio
import contextlib
import io
import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncGenerator,
    Dict,
    List,
    NamedTuple,
    Optional,
    Tuple,
    cast,
)

from app import platform_events
from app.config.constants.ai_models import AzureDocIntelligenceModel, OCRProvider
from app.config.constants.arangodb import (
    CollectionNames,
    ExtensionTypes,
    ProgressStatus,
)
from app.config.constants.service import config_node_constants
from app.connectors.core.registry.code_indexing_flags import (
    GENERATED_SWITCH_CONNECTORS,
    generated_code_on,
)
from app.connectors.sources.localKB.push.contract import parse_revision_id
from app.events.emptied_record import drop_previous_vectors_of_emptied_record
from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    DocumentProcessingError,
    IndexingError,
    MultimodalModelNotConfiguredError,
    RecordDeletedError,
    RecordStatusUpdateError,
)
from app.exceptions.non_retryable import NonRetryableError
from app.models.blocks import (
    Block,
    BlockContainerIndex,
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    BlockType,
    CitationMetadata,
    DataFormat,
    GroupType,
    Point,
    SemanticMetadata,
)
from app.models.entities import (
    Record,
    is_judged_by_name,
    labels_that_type,
)
from app.models.record_convert import (
    convert_record_dict_to_record,  # re-exported for existing importers
    stamp_parse_outcome,  # re-exported: the one place the OCR flag is stamped
)
from app.modules.artifacts.reader import (
    LegacyRecordArtifactReader,
    record_artifact_reader,
)
from app.modules.code_graph import enabled as code_graph_switch
from app.modules.code_graph.block_projection import (
    BlockProjectionContext,
    drop_code_file_blocks,
    write_code_file_blocks_to_graph,
)
from app.modules.indexing import keep_old_copy, run_copy
from app.modules.indexing.connector_off_events import indexed_checksum_fields
from app.modules.indexing.embed_resume import chain_end_fields
from app.modules.indexing.parse_now_marker import (
    run_settings,
    shape_status_write,
    store_only_active,
)
from app.modules.indexing.replaced_content import follows_its_content, write_end
from app.modules.ocr.images import CAP_REASONS, UnreadableImageError, read_image
from app.modules.ocr.result import MEMORY_LIMIT
from app.modules.parsers import parse_pool
from app.modules.parsers.code_parser import engine as code_parser_engine
from app.modules.parsers.code_parser.file_role import FileRole
from app.modules.parsers.code_parser.lang_config import detect_language
from app.modules.parsers.code_parser.routing import (
    CodeFilePlan,
    CodeFileRoute,
    SkipCause,
    plan_code_file,
    repository_text_skip,
)
from app.modules.parsers.csv.csv_parser import (
    CSVParser,
    cap_tables,
    delimited_text,
)
from app.modules.parsers.email.msg_parser import MAIL_TO_HTML
from app.modules.parsers.epub.epub_reader import read_epub
from app.modules.parsers.excel.excel_parser import ExcelParser
from app.modules.parsers.lightweight_group_parsers import lightweight_group_parsers
from app.modules.parsers.loop_offload import HTML_CLEAN_THRESHOLD_BYTES, html_pass
from app.modules.parsers.markdown.image_references import extract_and_replace_images
from app.modules.parsers.markdown.markdown_parser import MarkdownParser
from app.modules.parsers.pdf.docling_processor import DoclingProcessor
from app.modules.parsers.pdf.ocr_handler import OCRHandler
from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from app.modules.parsers.plain_table_layout import (
    is_row_cap_note,
    row_cap_note,
    table_row_cap,
)
from app.modules.parsers.pptx.pptx_parser import mark_slides
from app.modules.parsers.push_origin import (
    assert_images_inline,
    content_is_push_origin,
    record_is_push_origin,
)
from app.modules.parsers.text.plain_text_parser import plain_text_to_blocks
from app.modules.parsers.text.source_text import (
    is_document_name,
    is_repository_connector,
    packs_source_lines,
)
from app.modules.parsers.text_decoding import decode_text
from app.modules.parsers.unaddressed_images import unaddressed_images_note
from app.modules.parsers.unread_pictures import note_for_unread_pictures
from app.modules.pipeline.ai_mode import TABLE_LLM, indexing_allows, indexing_mode
from app.modules.pipeline.fingerprint import content_revision
from app.modules.record_metadata.projection import (
    DOWNLOADED_REV,
    NOT_PROVIDED,
    PROVIDED_PROPERTIES,
    PUSHED_REVISION_ID,
)
from app.modules.record_metadata.push_properties import push_properties
from app.modules.transformers.document_extraction import mark_generated
from app.modules.transformers.pipeline import IndexingPipeline
from app.modules.transformers.transformer import SYMBOLS_ONLY, TransformContext
from app.services.docling.client import DoclingClient
from app.services.graph_db.common.record_visibility import (
    PENDING_VIRTUAL_RECORD_ID,
    indexed_copy_fields,
)
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.parsing.interface import (
    ParseError,
    ParseErrorCode,
    UnreadableFileError,
    damaged_file_reason,
)
from app.services.parsing.text_fallback import (
    indexed_as_text_note,
    is_content_rejection,
    note_parse,
    read_text,
    record_text_fallback,
    take_unsupported_content_note,
)
from app.services.permissions.mode import scope_fields_enabled
from app.services.permissions.structure_generation import leaving_vrid
from app.services.resource_governor.kinds import ParseKind
from app.utils.aimodels import INDEXING_SDK_RETRIES, is_multimodal_llm
from app.utils.concurrency import MAX_CONCURRENT_PAGE_BUILDS
from app.utils.cpu_offload import offload_if_large
from app.utils.error_class import error_text, log_failure
from app.utils.image_utils import fit_inline_images, get_extension_from_mimetype
from app.utils.indexing_timing import note
from app.utils.libreoffice_convert import (
    LibreOfficeCouldNotReadFileError,
    convert_with_libreoffice,
)
from app.utils.llm import (
    MODEL_NOT_STARTED,
    LLMNotConfiguredError,
    LLMUnavailableError,
    ModelNotAllowedError,
    get_embedding_model_config,
    get_llm,
    get_llm_for_role,
    load_ai_models,
    require_placement,
    vision_model_config,
)
from app.utils.spool import SpoolHandle
from app.utils.table_enrichment import enhance_tables_with_llm
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import (
    GENERATED_NOT_PARSED,
    IMAGE_HAS_NO_TEXT,
    IMAGE_TEXT_NOT_READ,
    IMAGE_TOO_LARGE_FOR_MEMORY,
    IMAGE_TOO_WIDE,
    INDEXING_NOTE_FIELD,
    SCANNED_DOCUMENT_NEEDS_OCR,
    image_over_its_caps,
    image_partly_read,
    page_detection_failed_note,
    text_file_too_large,
    unreadable_pages_note,
)

if TYPE_CHECKING:
    from app.modules.ocr.limits import OcrLimits
    from app.modules.ocr.provider import OcrProvider
    from app.modules.pipeline.ingress import StageIngress


SCANNED_PDF_NO_OCR_MESSAGE = SCANNED_DOCUMENT_NEEDS_OCR


class Checkpoint(NamedTuple):
    """What an interrupted run stored for a revision: its blocks, semantic metadata and whether OCR read it whole."""

    blocks: BlocksContainer
    semantic: Any
    is_vlm_ocr_processed: bool | None = None

# A mail's worker past this is stuck on the file, not slow.
MSG_PARSE_TIMEOUT_SECONDS = 60


def _downloaded_revision(blocks_data: object) -> str | None:
    """``contentRev`` of the downloaded bytes, as the run computes it; None when the input is not the bytes.

    Only bytes are the downloaded document: the run hashes bytes for ``contentRev`` (a text it was handed is
    stripped before it gets here), so a hash of anything else would not be comparable. Never raises.
    """
    if isinstance(blocks_data, (bytes, bytearray)):
        return content_revision(bytes(blocks_data))
    return None


def _dumps_payload(payload: object) -> bytes:
    return json.dumps(payload, default=str, ensure_ascii=False).encode("utf-8")


async def _html_pass(html_parser: object, method: str, html: str) -> str:
    """See ``loop_offload.html_pass``; the threshold is read here so it can be tuned per module."""
    return await html_pass(html_parser, method, html, threshold_bytes=HTML_CLEAN_THRESHOLD_BYTES)



async def plan_repository_code(
    graph_provider: IGraphDBProvider, config_service: object, record_id: str, record_doc: Mapping[str, Any],
    record_name: str, file_path: str | None, extension: str | None, content: bytes, *, repository_connector: bool,
    connector_name: str | None = None,
) -> CodeFilePlan:
    """The one plan of a file on the code path, whoever sent the event (a sync, a reindex, the requeue, a twin follow-up).

    ``plan_code_file`` as is, except for a code file of a connector with "Index Generated Code" on: a file its generator marked,
    or one the connector gave the generated role (by path or ``linguist-generated``), is planned symbols-only when it has a
    grammar and skipped as generated when it has none (a data or text file: no record before the switch existed, never embedded).
    The switch is read first (cached): off, the plan is ``plan_code_file``'s and the role is never read. The role
    (``codeFiles.fileRole``) is read only with the switch on, and a read that fails raises: read as "off" or "no role", a
    generated file would be embedded and classified, or a kept one skipped."""
    labelled_by = connector_name or record_doc.get("connectorName")
    repository_file = is_judged_by_name({"recordType": record_doc.get("recordType"), "connectorName": labelled_by})
    record_name, file_path = labels_that_type(labelled_by, record_name, file_path)
    connector = record_doc.get("connectorName")  # the switch is the stored record's connector's
    plan = plan_code_file(
        record_name, file_path, extension, content, repository_file=repository_file, repository_connector=repository_connector,
    )
    if not repository_file or connector not in GENERATED_SWITCH_CONNECTORS:
        return plan
    if plan.route is CodeFileRoute.SKIP and not plan.generated_candidate:
        return plan  # refused for another reason: the switch never changes those
    if not await generated_code_on(
        config_service, connector, record_doc.get("connectorId"), not_before_ms=record_doc.get("createdAtTimestamp"),
    ):
        return plan
    if plan.route is not CodeFileRoute.SKIP:
        code_file = await graph_provider.get_document(record_id, CollectionNames.CODE_FILES.value, raise_on_error=True)
        if (code_file or {}).get("fileRole") != FileRole.GENERATED.value:
            return plan
    return plan_code_file(
        record_name, file_path, extension, content, repository_file=True, repository_connector=repository_connector,
        generated_ok=True, generated_role=plan.route is not CodeFileRoute.SKIP,
    )

class Processor:
    def __init__(
        self,
        logger,
        config_service,
        indexing_pipeline,
        graph_provider: IGraphDBProvider,
        parsers,
        document_extractor,
        sink_orchestrator,
        stage_ingress: "StageIngress | None" = None,
    ) -> None:
        self.logger = logger
        self.logger.info("Initializing Processor")
        self.indexing_pipeline = indexing_pipeline
        self.graph_provider = graph_provider
        self.parsers = parsers
        # Records this run wrote a plain-text note for (read by the event processor when the run ends).
        self.fallback_noted: set[str] = set()
        self.config_service = config_service
        self.document_extraction = document_extractor
        self.sink_orchestrator = sink_orchestrator
        self.stage_ingress = stage_ingress
        # The sink releases abandoned copies (a swap that failed, an orphaned write) through the pipeline's one release owner.
        release = getattr(indexing_pipeline, "release_abandoned_virtual_record", None)
        if release is not None:
            sink_orchestrator.bind_release_owner(release)

        # Initialize Docling client for external service
        self.docling_client = DoclingClient(config_service=self.config_service)
        # Shared local block-builder: parsing (DoclingDocument) is fetched either
        # from the external Docling service (PDF) or parsed in-process (DOCX/PPTX/OCR),
        # but block construction (incl. LLM table enrichment) always happens here.
        self.docling_processor = DoclingProcessor(logger=self.logger, config=self.config_service)

    async def _get_llm_for_role(
        self, role: str, *, reasoning_effort: str | None = None, sdk_retries: int | None = None,
    ):
        """Resolve LLM for a role."""
        return await get_llm_for_role(
            self.config_service, role, reasoning_effort=reasoning_effort, sdk_retries=sdk_retries,
        )

    async def _table_llm_or_none(self) -> Any | None:  # noqa: ANN401
        """The model a spreadsheet's tables are summarised with, or None when no model is set up: the rows are then
        indexed as plain text. A model that cannot be built or settings that cannot be read still raise."""
        try:
            llm, _ = await self._get_llm_for_role(
                "indexing", reasoning_effort="low", sdk_retries=INDEXING_SDK_RETRIES,
            )
        except LLMNotConfiguredError:
            self.logger.info("No AI model is set up: the spreadsheet is indexed with plain row text")
            return None
        except (IndexingError, LLMUnavailableError):
            raise
        except Exception as exc:
            raise LLMUnavailableError(MODEL_NOT_STARTED) from exc
        return llm

    def _pipeline(self) -> IndexingPipeline:
        return IndexingPipeline(
            document_extraction=self.document_extraction,
            sink_orchestrator=self.sink_orchestrator,
            stage_ingress=self.stage_ingress,
        )

    def _convert_record(self, record_dict: dict) -> Record:
        """Map a record document to a Record model."""
        return convert_record_dict_to_record(record_dict)

    def _create_transform_context(
        self,
        record,
        event_type: Optional[str] = None,
        prev_virtual_record_id: Optional[str] = None,
        provided_properties: object = NOT_PROVIDED,
        downloaded_rev: str | None = None,
        pushed_revision_id: str | None = None,
        *,
        whole_document_ocr: bool = False,
    ) -> TransformContext:
        """Create TransformContext with per-invocation reconciliation context.

        ``provided_properties`` is what the pushed content said about the record's values
        (``push_properties``); ``NOT_PROVIDED`` puts nothing in the settings. ``downloaded_rev`` is the
        ``contentRev`` of the bytes the run parsed: the sink stores the run's content under it, not under
        whatever revision the record names when the sink reads it.

        ``whole_document_ocr`` says that OCR read the whole document: the record's ``isVLMOcrProcessed`` is stamped
        from it, so every indexing writes the flag of the parse it indexes and never a stale one.
        """
        stamp_parse_outcome(record, whole_document_ocr=whole_document_ocr)
        # The parse-now run, if any, rides in the settings (see parse_now_marker).
        settings = run_settings()
        if provided_properties is not NOT_PROVIDED:
            settings[PROVIDED_PROPERTIES] = provided_properties
        if downloaded_rev is not None:
            settings[DOWNLOADED_REV] = downloaded_rev
        if isinstance(pushed_revision_id, str) and pushed_revision_id:
            settings[PUSHED_REVISION_ID] = pushed_revision_id
        extra = {"settings": settings} if settings else {}
        return TransformContext(
            record=record,
            event_type=event_type,
            prev_virtual_record_id=prev_virtual_record_id,
            **extra,
        )

    async def load_checkpoint(
        self, virtual_record_id: str, org_id: str, rev: str
    ) -> Checkpoint | None:
        """The blocks, semantic metadata and OCR flag the interrupted run stored for ``virtual_record_id``.

        Loading is only a shortcut, so anything that stops it (a missing, oversized, truncated or
        undecodable document, a storage outage, a blob written for another revision than ``rev``)
        returns ``None`` and the attempt parses as it always did. It never raises: a failure that
        repeated on every retry would otherwise turn a recoverable record into a failed one.
        """
        blob_storage = self.sink_orchestrator.blob_storage
        try:
            lookup = await blob_storage.get_document_id_by_virtual_record_id(virtual_record_id)
            if not lookup or lookup.get("storedRev") != rev:
                self.logger.debug("No stored blocks of this revision for %s; parsing again", virtual_record_id)
                return None
            # The stored record itself, not the configured reader: the checkpoint must be the exact
            # document this revision wrote, and an artifact fallback would weaken that check.
            blob = await LegacyRecordArtifactReader(blob_storage).read_record(
                virtual_record_id, org_id, lookup=lookup, exact=True
            )
            containers = blob.get("block_containers") if isinstance(blob, dict) else None
            if not isinstance(containers, dict) or not (containers.get("blocks") or containers.get("block_groups")):
                return None
            container = BlocksContainer.model_validate(containers)
            raw_semantic = blob.get("semantic_metadata")
            semantic = SemanticMetadata.model_validate(raw_semantic) if raw_semantic else None
        except Exception as exc:
            self.logger.warning(
                "Stored blocks of %s could not be loaded (%s); parsing again", virtual_record_id, type(exc).__name__
            )
            return None
        return Checkpoint(container, semantic, blob.get("is_vlm_ocr_processed") is True)

    async def load_stored_blocks(self, virtual_record_id: str, org_id: str) -> BlocksContainer | None:
        """The blocks stored for ``virtual_record_id``, whatever revision wrote them; ``None`` when nothing is stored.

        For the row texts an update keeps (``table_row_memory``), which a stored record of any revision can give. Raises on a
        read that fails; the caller treats that as no rows.
        """
        blob = await record_artifact_reader(self.sink_orchestrator.blob_storage).read_record(virtual_record_id, org_id)
        containers = blob.get("block_containers") if isinstance(blob, dict) else None
        return BlocksContainer.model_validate(containers) if isinstance(containers, dict) else None

    async def resume_from_checkpoint(
        self,
        record_id: str,
        checkpoint: Checkpoint,
        virtual_record_id: str,
        event_type: Optional[str] = None,
        prev_virtual_record_id: Optional[str] = None,
    ) -> AsyncGenerator[PipelineEvent, None]:
        """Index a record from the blocks an interrupted run stored, without parsing or enriching it again."""
        container, semantic, whole_document_ocr = checkpoint
        record_doc = await self.graph_provider.get_document(
            record_id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        if record_doc is None:
            raise RecordDeletedError(record_id)
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))

        record = self._convert_record(record_doc)
        record.block_containers = container
        record.virtual_record_id = virtual_record_id
        if semantic is not None:
            record.semantic_metadata = semantic
        ctx = self._create_transform_context(
            record, event_type, prev_virtual_record_id, whole_document_ocr=whole_document_ocr is True
        )
        await self._pipeline().apply(ctx)
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))

    async def _any_model_reads_images(self, record_id: str) -> bool:
        """Whether a configured model can read images, by the rule image descriptions and VLM OCR follow.

        One a placement rule refuses reads none: counted, the image would be indexed with nothing to read it instead
        of waiting for a model that can.
        """
        try:
            ai_models = await load_ai_models(self.config_service, raise_on_error=True)
        except Exception as e:
            raise AISettingsUnavailableError(
                "Could not read the workspace's AI settings", record_id=record_id,
            ) from e
        found = vision_model_config(ai_models)
        if found is None:
            return False
        model_type, config = found
        try:
            await require_placement(self.config_service, config.get("provider", ""), config, model_type=model_type)
        except ModelNotAllowedError as e:
            log_failure(
                self.logger, "image.reader_not_allowed", e, level=logging.WARNING, include_error_text=False,
                record_id=record_id,
            )
            return False
        return True

    async def process_image(self, record_id, content, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None, image_type: str | None = None) -> AsyncGenerator[Dict[str, Any], None]:
        """Process image content, yielding phase completion events.

        *image_type* is the type the dispatch read off the record's extension or mime. It picks the parser before the
        stored mime does: a source that stored a generic mime (``application/octet-stream``) for a ``.bmp`` reaches
        here by its extension, and its mime names no parser.
        """
        try:
            # Initialize image parser
            self.logger.debug("Processing image content")
            if not content:
                raise Exception("No image data provided")

            record = await self.graph_provider.get_document(
                record_id, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record is None:
                raise RecordDeletedError(record_id)

            try:
                _, config = await self._get_llm_for_role(
                    "indexing", reasoning_effort="low", sdk_retries=INDEXING_SDK_RETRIES,
                )
            except (IndexingError, LLMUnavailableError):
                raise  # an outage, no model at all, or a placement refusal keeps its own answer
            except Exception as e:
                # An indexing model that cannot be built reads no images; a configured model that does may still.
                log_failure(
                    self.logger, "image.indexing_model_unbuilt", e, level=logging.WARNING, include_error_text=False,
                    record_id=record_id,
                )
                config = {}
            is_multimodal_llm = bool(config.get("isMultimodal")) or await self._any_model_reads_images(record_id)

            embedding_config = await get_embedding_model_config(self.config_service)
            is_multimodal_embedding = embedding_config.get("isMultimodal") if embedding_config else False
            if not is_multimodal_embedding and not is_multimodal_llm:
                try:
                    status_fields = {
                        "indexingStatus": ProgressStatus.ENABLE_MULTIMODAL_MODELS.value,
                        "extractionStatus": ProgressStatus.NOT_STARTED.value,
                        "processingStartedAt": None,
                    }
                    # Left IN_PROGRESS with processingStartedAt cleared, the record reads as a
                    # crashed parse and stale recovery requeues it on every pass.
                    if record.get("parsingStatus") == ProgressStatus.IN_PROGRESS.value:
                        status_fields["parsingStatus"] = ProgressStatus.ENABLE_MULTIMODAL_MODELS.value
                    fields = shape_status_write(status_fields)
                    if follows_its_content(record.get("connectorName")):
                        success = await write_end(self.graph_provider, record_id, fields)
                    else:
                        success = await self.graph_provider.update_node(record_id, CollectionNames.RECORDS.value, fields)
                    if not success:
                        self.logger.warning(
                            "Failed to update indexing status for record %s - record may not exist",
                            record_id,
                        )
                    # Yield both events since we're skipping processing
                    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    return
                except IndexingError:
                    raise
                except Exception as e:
                    raise DocumentProcessingError(
                        "Error updating record status: " + str(e),
                        doc_id=record_id,
                        details={"error": str(e)},
                    ) from e

            mime_type = record.get("mimeType")
            if image_type in self.parsers:
                extension = image_type
            else:
                if mime_type is None:
                    raise Exception("No mime type present in the record from graph db")
                extension = get_extension_from_mimetype(mime_type)

            parser = self.parsers.get(extension)
            if not parser:
                raise Exception(f"Unsupported extension: {extension}")

            # Decoding a picture or drawing an SVG is CPU work: off the event loop.
            block_containers = await asyncio.to_thread(parser.parse_image, content, extension)
            record = self._convert_record(record)
            record.block_containers = block_containers
            record.virtual_record_id = virtual_record_id

            # Signal parsing complete
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)

            # Signal indexing complete
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))

            self.logger.debug("Image processing completed successfully")
            return
        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=record_id,
                details={"error": str(e)},
            ) from e


    async def process_image_with_ocr(
        self, record_id: str, content: bytes, virtual_record_id: str, *, provider: "OcrProvider", limits: "OcrLimits",
        extension: str, event_type: str | None = None, prev_virtual_record_id: str | None = None,
    ) -> AsyncGenerator[PipelineEvent, None]:
        """A picture in a Private AI mode: its text read by the org's local OCR provider (``ocr.images``) and indexed
        as plain text. A picture with no text, or one the caps or the engines left unread, ends EMPTY with a reason."""
        record = await self.graph_provider.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
        if record is None:
            raise RecordDeletedError(record_id)
        try:
            read = await read_image(content, provider, limits, self.logger)
        except UnreadableImageError:
            raise UnreadableFileError(extension, damaged_file_reason(extension)) from None
        content = None
        text = read.text
        if not text.strip():
            reasons = set(read.skipped.values())
            if reasons == {"image_too_wide"}:
                reason = IMAGE_TOO_WIDE
            elif MEMORY_LIMIT in reasons and reasons <= CAP_REASONS:
                reason = IMAGE_TOO_LARGE_FOR_MEMORY
            elif reasons and reasons <= CAP_REASONS:
                reason = image_over_its_caps(reasons, limits.max_page_mpixels, limits.max_pages)
            elif reasons:
                reason = IMAGE_TEXT_NOT_READ
            else:
                reason = IMAGE_HAS_NO_TEXT
            await self._mark_record(
                record_id, ProgressStatus.EMPTY, extra_fields={"reason": reason},
                event_type=event_type, prev_virtual_record_id=prev_virtual_record_id,
            )
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
            return
        async for event in self.process_plain_text_document(
            str(record.get("recordName") or "image"), record_id, text, virtual_record_id,
            event_type=event_type, prev_virtual_record_id=prev_virtual_record_id,
        ):
            if event.event == IndexingEvent.INDEXING_COMPLETE and read.skipped:
                # A fresh note: the end of the run keeps it (a full read later drops it, as a parse's note).
                # Registered before the write, so a failed write leaves the note already stored in place.
                self.__dict__.setdefault("fallback_noted", set()).add(record_id)
                try:
                    await self.graph_provider.update_node(
                        record_id, CollectionNames.RECORDS.value,
                        {INDEXING_NOTE_FIELD: image_partly_read(
                            read.frames - len(read.skipped), read.frames, read.skipped.values(), limits.max_page_mpixels,
                        )},
                    )
                except Exception as exc:
                    self.logger.warning("Could not note the unread pages of %s: %s", record_id, type(exc).__name__)
            yield event

    async def process_gmail_message(
        self,
        recordName: str,
        recordId: str,
        version: int | str,
        source: str,
        orgId: str,
        mail_content: bytes | str,
        virtual_record_id: str,
        event_type: Optional[str] = None,
        prev_virtual_record_id: Optional[str] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process Gmail message, yielding phase completion events."""

        async for event in self.process_html_document(
            recordName=recordName,
            recordId=recordId,
            version=version,
            source=source,
            orgId=orgId,
            html_binary=mail_content,
            virtual_record_id=virtual_record_id,
            event_type=event_type,
            prev_virtual_record_id=prev_virtual_record_id,
        ):
            yield event

        self.logger.debug("Gmail Message processing completed successfully using HTML processing.")

    async def process_pdf_with_pdf_plumber(self, recordName, recordId, pdf_binary, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None, spool_handle: Optional[SpoolHandle] = None) -> AsyncGenerator[Dict[str, Any], None]:
        """Process PDF using PdfPlumber+OpenCV processor, yielding phase completion events.

        ``spool_handle`` is the record's spool file when its download was large: the parse jobs then carry its path
        and ``pdf_binary`` is not used. The caller keeps the handle until the parse is done.
        """
        self.logger.debug(f"Starting PDF document processing for record: {recordId}")
        try:
            self.logger.debug("Processing PDF binary content using PdfPlumber+OpenCV processor")

            record_name = recordName if recordName.endswith(".pdf") else f"{recordName}.pdf"

            processor = PDFPlumberOpenCVProcessor(
                logger=self.logger,
                config=self.config_service,
            )

            # Phase 1: Parse PDF layout (no LLM calls)
            source = spool_handle if spool_handle is not None else pdf_binary
            # Pages drawn as outlines have no text layer: they are read with OCR, replacing their regions.
            # Indexing runs the generic OCR route on every PDF in a Private mode before this parse (events.py).
            parsed = await processor.parse_document_with_page_ocr(
                record_name, source, private_ocr_done=True, table_model=True, record_id=recordId,
            )
            parsed_data = parsed.pages
            pdf_binary = source = spool_handle = None
            # Said on the record before indexing starts, so a run that fails later still leaves it true of this parse.
            if parsed.detection_failed:
                await self._note_unreadable_pages(recordId, [], note=page_detection_failed_note())
            elif parsed.unread_pages:
                await self._note_unreadable_pages(recordId, parsed.unread_pages)
            parsed = None

            # Signal parsing complete
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            # Phase 2: Create blocks (involves LLM calls for tables)
            block_containers = await processor.create_blocks(parsed_data)
            parsed_data = processor = None

            record = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )

            if record is None:
                raise RecordDeletedError(recordId)

            record = self._convert_record(record)
            record.block_containers = block_containers
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)

            # Signal indexing complete
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))

            self.logger.debug(f"PDF processing completed for record: {recordId}, using PdfPlumber+OpenCV processor")
            return
        # A parse that waited out its slot is queue time, handed back by the consumer only as itself.
        except (IndexingError, RequeueWithoutAttempt):
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def process_pdf_with_docling(self, recordName, recordId, pdf_binary, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None) -> AsyncGenerator[Dict[str, Any], None]:
        """Process PDF with Docling, yielding phase completion events."""
        self.logger.debug(f"Starting PDF document processing for record: {recordId}")
        try:
            self.logger.debug("Processing PDF binary content using external Docling service")

            record_name = recordName if recordName.endswith(".pdf") else f"{recordName}.pdf"

            # Phase 1: Parse PDF via the external Docling service (no LLM calls)
            doc = await self.docling_client.parse_pdf_batched(record_name, pdf_binary)
            # Nothing reads the file again; the caller drops its copy on PARSING_COMPLETE.
            pdf_binary = None

            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            # Phase 2: Create blocks locally (involves LLM calls for tables)
            block_containers = await self.docling_processor.create_blocks(doc)
            # The parsed document is not needed once its blocks exist, so it does not live through embedding.
            doc = None

            record = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )

            if record is None:
                raise RecordDeletedError(recordId)

            record = self._convert_record(record)
            record.block_containers = block_containers
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)

            # Signal indexing complete
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))

            self.logger.debug(f"PDF processing completed for record: {recordId}, using external Docling service")
            return
        except (IndexingError, NonRetryableError, LLMUnavailableError):
            # A deliberate stop (a table model call refused for good, or one the record waits to repeat) is not a Docling
            # failure: reported as one after PARSING_COMPLETE, it became a counted error and the classifier never saw the stop.
            raise
        except Exception as e:
            # Swallowed (the PdfPlumber path runs next), so logged here once; docling's text can quote the file name.
            log_failure(
                self.logger, "index.parse_fallback", e, level=logging.WARNING, parser="docling", include_error_text=False,
            )
            yield PipelineEvent(event=IndexingEvent.DOCLING_FAILED, data=PipelineEventData(record_id=recordId))

    async def process_pdf_document_with_ocr(
        self, recordName, recordId, version, source, orgId, pdf_binary, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process PDF document with OCR, yielding phase completion events."""
        self.logger.debug(
            f"Starting PDF document processing for record: {recordId}"
        )

        try:
            self.logger.debug("Processing PDF binary content")
            # Get OCR configurations. A store that does not answer is an outage,
            # retried: AISettingsUnavailableError is an IndexingError, which the
            # handler below re-raises as it is. Settings never saved read as none.
            try:
                ai_models = await self.config_service.get_config(
                    config_node_constants.AI_MODELS.value, raise_on_error=True
                )
            except Exception as e:
                raise AISettingsUnavailableError(
                    "Could not read the workspace's AI settings",
                    record_id=recordId,
                    details={"error": str(e)},
                ) from e
            if not isinstance(ai_models, dict):
                ai_models = {}
            ocr_configs = ai_models.get("ocr") or []

            # Configure OCR handler
            self.logger.debug("Configuring OCR handler")
            handler = None

            provider = None
            for config in ocr_configs:
                provider = config["provider"]
                self.logger.debug(f"Checking OCR provider: {provider}")

                if provider == OCRProvider.VLM_OCR.value:
                    self.logger.debug("Setting up VLM OCR handler")
                    handler = OCRHandler(
                        self.logger,
                        OCRProvider.VLM_OCR.value,
                        config=self.config_service
                    )
                    break

            if not handler:
                # Check if multimodal LLM is available
                self.logger.debug("Checking for multimodal LLM availability")
                has_multimodal_llm = False

                try:
                    llm_configs = ai_models.get("llm", [])
                    for llm_config in llm_configs:
                        if is_multimodal_llm(llm_config):
                            has_multimodal_llm = True
                            self.logger.debug(f"Found multimodal LLM: {llm_config.get('provider')}")
                            break
                except Exception as e:
                    self.logger.warning(f"Error checking for multimodal LLM: {error_text(e)}")

                if has_multimodal_llm:
                    self.logger.debug("Setting up VLM OCR handler (multimodal LLM detected)")
                    handler = OCRHandler(self.logger, OCRProvider.VLM_OCR.value, config=self.config_service)
                    provider = OCRProvider.VLM_OCR.value
                else:
                    # Final on the first try: retrying cannot add a model.
                    raise MultimodalModelNotConfiguredError(SCANNED_PDF_NO_OCR_MESSAGE, doc_id=recordId)

            # Process document
            self.logger.debug("Processing document with OCR handler")
            ocr_result = await handler.process_document(pdf_binary)
            pdf_binary = handler = None

            self.logger.debug("OCR processing completed")



            if provider == OCRProvider.VLM_OCR.value:
                pages = ocr_result.get("pages", [])
                unreadable_pages = ocr_result.get("unreadable_pages") or []
                self.logger.debug(f"Processing {len(pages)} pages from VLM OCR")

                # Phase 1: Parse all pages with Docling (no LLM calls yet)
                all_conv_results = []
                processor = self.docling_processor

                for page in pages:
                    page_number = page.get("page_number")
                    page_markdown = page.get("markdown", "")

                    if not page_markdown.strip():
                        self.logger.debug(f"Skipping empty page {page_number}")
                        continue

                    # Parse each page through DoclingProcessor (no LLM calls).
                    # Strip leading dots from the stem
                    safe_stem = Path(recordName).stem.lstrip(".") or "document"
                    page_filename = f"{safe_stem}_page_{page_number}.md"
                    md_bytes = page_markdown.encode('utf-8')

                    try:
                        conv_res = await processor.parse_document(page_filename, md_bytes)
                        all_conv_results.append((page_number, conv_res))
                    except Exception:
                        note(page=page_number)
                        raise

                # Signal parsing complete after all pages are parsed
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

                # Phase 2: Create blocks for all pages (involves LLM calls for tables).
                # Fan out create_blocks with a cap; cancel stragglers on the first failure
                # so we keep today's fail-fast. Results stay in page order for the
                # sequential index-offset merge below.
                page_build_semaphore = asyncio.Semaphore(MAX_CONCURRENT_PAGE_BUILDS)

                async def _create_page_blocks(
                    page_number: int, conv_res: Any
                ) -> Optional[BlocksContainer]:
                    async with page_build_semaphore:
                        try:
                            return await processor.create_blocks(
                                conv_res, page_number=page_number
                            )
                        except Exception:
                            note(page=page_number)
                            raise

                page_build_tasks = [
                    asyncio.create_task(_create_page_blocks(page_number, conv_res))
                    for page_number, conv_res in all_conv_results
                ]
                try:
                    page_block_results = await asyncio.gather(*page_build_tasks)
                except Exception:
                    for task in page_build_tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*page_build_tasks, return_exceptions=True)
                    raise

                combined_block_containers = BlocksContainer()
                for page_block_containers in page_block_results:
                    if page_block_containers:
                        combined_block_containers.extend(page_block_containers)
                # The OCR pages and their parsed documents are not needed once the blocks exist.
                ocr_result = pages = all_conv_results = page_build_tasks = page_block_results = page_block_containers = None
                processor = None

                self.logger.debug(
                    f"Combined {len(combined_block_containers.blocks)} blocks and "
                    f"{len(combined_block_containers.block_groups)} block groups from all pages"
                )

                # Get record and run indexing pipeline
                record = await self.graph_provider.get_document(recordId, CollectionNames.RECORDS.value, raise_on_error=True)
                if record is None:
                    raise RecordDeletedError(recordId)

                record = self._convert_record(record)
                record.block_containers = combined_block_containers
                record.virtual_record_id = virtual_record_id

                ctx = self._create_transform_context(
                    record, event_type, prev_virtual_record_id, whole_document_ocr=True
                )
                pipeline = self._pipeline()
                await pipeline.apply(ctx)

                if unreadable_pages:
                    await self._note_unreadable_pages(recordId, unreadable_pages)

                # Signal indexing complete
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))

                self.logger.debug("PDF processing completed successfully using VLM OCR")
                return
            else:
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            blocks_from_ocr = ocr_result.get("blocks", [])
            blocks = []
            index = 0
            table_rows = {}
            if blocks_from_ocr:
                for block in blocks_from_ocr:
                    if isinstance(block, Block):
                        block.index = index
                        blocks.append(block)
                        block_type = block.type
                        if block_type == BlockType.TABLE_ROW:
                            if block.parent_index not in table_rows:
                                table_rows[block.parent_index] = []
                            table_rows[block.parent_index].append(BlockContainerIndex(block_index=index))
                        index += 1

                    else:
                        paragraph = block
                        if paragraph and paragraph.get("content"):
                            bounding_boxes = None
                            if paragraph.get("bounding_box"):
                                try:
                                    bounding_boxes = [Point(x=p["x"], y=p["y"]) for p in paragraph["bounding_box"]]
                                except (TypeError, KeyError) as e:
                                    self.logger.warning(f"Failed to process bounding boxes: {error_text(e)}")
                                    bounding_boxes = None

                            blocks.append(
                                Block(
                                    index=index,
                                    type=BlockType.TEXT,
                                    format=DataFormat.TXT,
                                    data=paragraph["content"],
                                    comments=[],
                                    citation_metadata=CitationMetadata(
                                        page_number=paragraph.get("page_number"),
                                        bounding_boxes=bounding_boxes,
                                    ),
                                )
                            )
                            index += 1

            block_groups = ocr_result.get("tables", [])
            ocr_result = blocks_from_ocr = None
            for block_group in block_groups:
                # Convert list of BlockContainerIndex to BlockGroupChildren
                block_container_indices = table_rows.get(block_group.index, [])
                if block_container_indices:
                    block_indices = [child.block_index for child in block_container_indices if child.block_index is not None]
                    block_group.children = BlockGroupChildren.from_indices(block_indices=block_indices)
                else:
                    block_group.children = None
            record = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record is None:
                raise RecordDeletedError(recordId)
            record = self._convert_record(record)
            record.block_containers = BlocksContainer(blocks=blocks, block_groups=block_groups)
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)

            # Signal indexing complete
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))

            self.logger.debug("PDF processing completed successfully")
            return

        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def process_doc_document(
        self, recordName, recordId, version, source, orgId, doc_binary, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process DOC document, yielding phase completion events."""
        self.logger.debug(
            f"Starting DOC document processing for record: {recordId}"
        )
        # Convert DOC to DOCX and delegate
        parser = self.parsers[ExtensionTypes.DOC.value]
        doc_result = await parser.convert_doc_to_docx_async(doc_binary)
        async for event in self.process_docx_document(
            recordName, recordId, version, source, orgId, doc_result, virtual_record_id, event_type, prev_virtual_record_id
        ):
            yield event

    async def process_docx_document(
        self, recordName, recordId, version, source, orgId, docx_binary, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None, spool_handle: Optional[SpoolHandle] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process DOCX document, yielding phase completion events.

        Args:
            recordName (str): Name of the record
            recordId (str): ID of the record
            version (str): Version of the record
            source (str): Source of the document
            orgId (str): Organization ID
            docx_binary (bytes): Binary content of the DOCX file
            spool_handle: The record's spool file, when its download was large: Docling then reads the file by its
                path and ``docx_binary`` is not used. The caller keeps the handle until the parse is done.
        """
        self.logger.debug(
            f"Starting DOCX document processing for record: {recordId}"
        )

        try:
            # Convert binary to string if necessary
            # Initialize DocxParser and parse content
            self.logger.debug("Processing DOCX content")

            processor = self.docling_processor

            # Phase 1: Parse document with Docling (no LLM calls)
            # Docling falls back to the extension when it cannot tell the format from
            # the bytes, so the name must say DOCX, as it does for PPTX below.
            doc_name = recordName if recordName.lower().endswith(".docx") else f"{recordName}.docx"
            conv_res = await (processor.parse_document(doc_name, docx_binary) if spool_handle is None else processor.parse_spooled(doc_name, spool_handle))
            docx_binary = spool_handle = None

            # Signal parsing complete after Docling parsing
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            # Phase 2: Create blocks (involves LLM calls for tables)
            block_containers = await processor.create_blocks(conv_res)
            pictures_note = note_for_unread_pictures(block_containers, conv_res)
            conv_res = None
            if pictures_note:
                await self._note_unreadable_pages(recordId, [], note=pictures_note)

            record = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )

            if record is None:
                raise RecordDeletedError(recordId)
            record = self._convert_record(record)
            record.block_containers = block_containers
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)

            # Signal indexing complete
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))

            self.logger.debug("Docx/Doc processing completed successfully using docling")

        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def process_blocks(
        self, recordName, recordId, version, source, orgId, blocks_data, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process BlocksContainer and attach to record for indexing, yielding phase completion events.

        For BlockGroups with requires_processing=True, processes their markdown data
        through the configured markdown parser and merges the resulting blocks back
        into the container.

        Args:
            recordName (str): Name of the record
            recordId (str): ID of the record
            version (str): Version of the record
            source (str): Source of the document
            orgId (str): Organization ID
            blocks_data (bytes|str|dict): BlocksContainer data (JSON string, bytes, or dict)
            virtual_record_id (str): Virtual record ID
        """
        self.logger.debug(
            f"Starting Blocks Container processing for record: {recordId}"
        )

        # The revision of the bytes this run downloaded, taken before they are decoded: the pushed values are
        # accepted only while the record still names this revision (see ``_pushed_properties``).
        downloaded_rev = _downloaded_revision(blocks_data)
        downloaded_raw = blocks_data

        # Deserialize blocks_data to BlocksContainer
        if isinstance(blocks_data, bytes):
            blocks_data = blocks_data.decode('utf-8')

        if isinstance(blocks_data, str):
            blocks_dict = json.loads(blocks_data)
        elif isinstance(blocks_data, dict):
            blocks_dict = blocks_data
        else:
            raise ValueError(f"Invalid blocks_data type: {type(blocks_data)}")

        # Convert dict to BlocksContainer
        block_containers = BlocksContainer(**blocks_dict)
        unsupported_note = take_unsupported_content_note(block_containers)

        # Read before the groups are processed: the record's own push marker
        # decides whether a remote image may be fetched. A failed read raises,
        # so it is retried and never indexes the images away.
        record = await self.graph_provider.get_document(
            recordId, CollectionNames.RECORDS.value, raise_on_error=True
        )

        if record is None:
            raise RecordDeletedError(recordId)

        push_origin = content_is_push_origin(blocks_dict) or record_is_push_origin(record)

        # Process BlockGroups with requires_processing=True via markdown parser
        block_containers = await self._process_blockgroups(
            block_containers, recordName, allow_remote_fetch=not push_origin
        )
        if push_origin:
            assert_images_inline(block_containers)
        if unsupported_note:
            await self._note_unreadable_pages(recordId, [], note=unsupported_note)

        # Signal parsing complete after blocks are processed
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

        # Enhance TABLE BlockGroups with LLM summaries and row descriptions
        await enhance_tables_with_llm(block_containers, self.config_service, self.logger)

        # Read from the row above, before it becomes a Record: it is the row's revision the bytes are held to.
        provided_properties = (
            await self._pushed_properties(blocks_dict, record, downloaded_rev, downloaded_raw)
            if content_is_push_origin(blocks_dict)
            else NOT_PROVIDED
        )
        # The push the values were accepted under: the sink projects them only while the record still names it.
        accepted_revision_id = record.get("externalRevisionId") if provided_properties is not NOT_PROVIDED else None

        # Convert to Record entity and attach blocks
        record = self._convert_record(record)
        record.block_containers = block_containers
        record.virtual_record_id = virtual_record_id

        # Apply indexing pipeline
        ctx = self._create_transform_context(
            record,
            event_type,
            prev_virtual_record_id,
            provided_properties=provided_properties,
            downloaded_rev=downloaded_rev if content_is_push_origin(blocks_dict) else None,
            pushed_revision_id=accepted_revision_id,
        )
        pipeline = self._pipeline()
        await pipeline.apply(ctx)

        # Signal indexing complete
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))

        self.logger.debug("Blocks Container processing completed successfully")

    async def _fetch_rules(self, record_id: str) -> tuple[bool, bool]:
        """Whether indexing may fetch what a file links to, and whether the record was pushed. A record that is
        gone may not fetch."""
        record = await self.graph_provider.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
        pushed = record is not None and record_is_push_origin(record)
        return record is not None and not pushed, pushed

    async def _pushed_properties(
        self, blocks_dict: Mapping[str, Any], record_doc: Mapping[str, Any], downloaded_rev: str | None, downloaded_raw: object,
    ) -> object:
        """The values a push stored with these blocks, if this run may use them.

        They are accepted only when the revision of the bytes this run downloaded is the revision the record
        names now (``externalRevisionId``). A run that downloaded revision 1 and reads a record already at
        revision 2 would otherwise stamp revision-1 values as the newest. Anything that cannot be compared
        gives ``NOT_PROVIDED``: nothing is projected and no ``properties.json`` is written.

        Converting a large member is CPU work on the loop every record of this worker shares, so it runs in a
        thread above the size of the downloaded document (``offload_if_large``).
        """
        if downloaded_rev is None:
            platform_events.emit("record.pushed_properties.refused", outcome="unbound_input")
            return NOT_PROVIDED
        named = parse_revision_id(record_doc.get("externalRevisionId"))
        if named is None:
            platform_events.emit("record.pushed_properties.refused", outcome="unbound")
            return NOT_PROVIDED
        if named[2] != downloaded_rev:
            platform_events.emit("record.pushed_properties.refused", outcome="superseded")
            return NOT_PROVIDED
        return await offload_if_large(push_properties, blocks_dict, sized_arg=downloaded_raw)

    def _separate_block_groups_by_index(
        self, block_groups: List[BlockGroup]
    ) -> Tuple[List[BlockGroup], List[BlockGroup]]:
        """
        Separate block groups into those with valid index and those without.

        Args:
            block_groups: List of block groups to separate

        Returns:
            Tuple of (block_groups_with_index, block_groups_without_index)
        """
        block_groups_with_index: List[BlockGroup] = []
        block_groups_without_index: List[BlockGroup] = []

        for bg in block_groups:
            if bg.index is not None:
                block_groups_with_index.append(bg)
            else:
                block_groups_without_index.append(bg)

        return block_groups_with_index, block_groups_without_index

    def _group_parsers(self, *, allow_remote_fetch: bool) -> tuple[Any, Any]:
        """The markdown and HTML parsers for block-group content.

        Pushed content always takes the lightweight classes, so a Docling backend
        never sees it.
        """
        if allow_remote_fetch:
            return self.parsers.get(ExtensionTypes.MD.value), self.parsers.get(ExtensionTypes.HTML.value)
        return lightweight_group_parsers(logger=self.logger, config_service=self.config_service)

    async def _process_blockgroup_images(
        self, markdown_data: str, block_group_index: int, *, allow_remote_fetch: bool
    ) -> Tuple[str, Dict[str, str]]:
        """
        Extract images from markdown and convert URLs to base64.

        Args:
            markdown_data: Markdown content to process
            block_group_index: Index of the block group (for logging)

        Returns:
            Tuple of (modified_markdown, caption_map) where caption_map maps alt text to base64 URIs
        """
        caption_map: Dict[str, str] = {}
        modified_markdown = markdown_data

        md_parser, _ = self._group_parsers(allow_remote_fetch=allow_remote_fetch)
        image_parser = self.parsers.get(ExtensionTypes.PNG.value)

        if md_parser and image_parser:
            modified_markdown, images = await offload_if_large(
                md_parser.extract_and_replace_images, markdown_data
            )

            if images:
                # Collect all image URLs
                urls_to_convert = [image["url"] for image in images]

                # Convert URLs to base64
                base64_urls = await image_parser.urls_to_base64(
                    urls_to_convert, allow_remote_fetch=allow_remote_fetch
                )

                # Create caption map with base64 URLs
                for i, image in enumerate(images):
                    if base64_urls[i]:
                        caption_map[image["new_alt_text"]] = base64_urls[i]

                self.logger.debug(
                    f"Extracted {len(images)} images from BlockGroup {block_group_index}, "
                    f"converted {len([u for u in base64_urls if u])} to base64"
                )

        return modified_markdown, caption_map

    async def _process_single_blockgroup(
        self,
        block_group: BlockGroup,
        record_name: str,
        md_parser: MarkdownParser,
        *,
        allow_remote_fetch: bool,
    ) -> Tuple[List[BlockGroup], List[Block]]:
        """
        Process a single block group's markdown into blocks.

        Args:
            block_group: Block group to process
            record_name: Name of the record (for filename generation)
            md_parser: Markdown parser instance

        Returns:
            Tuple of (new_block_groups, new_blocks) from processing

        Raises:
            ValueError: If block group has no valid markdown data
        """
        # Extract markdown data from BlockGroup
        markdown_data = block_group.data
        if not markdown_data or not isinstance(markdown_data, str):
            raise ValueError(
                f"BlockGroup {block_group.index} has no valid markdown data"
            )

        # Extract and replace images from markdown, then convert URLs to base64
        modified_markdown, caption_map = await self._process_blockgroup_images(
            markdown_data, block_group.index, allow_remote_fetch=allow_remote_fetch
        )

        self.logger.debug(
            f"Processing BlockGroup {block_group.index} ({block_group.name})"
        )
        processed_blocks_container = await md_parser.parse_to_blocks(
            modified_markdown,
            caption_map=caption_map or None,
            name=block_group.name or record_name,
        )

        self.logger.debug(
            f"Processed BlockGroup {block_group.index}: "
            f"collected {len(processed_blocks_container.blocks)} blocks, "
            f"{len(processed_blocks_container.block_groups)} block_groups"
        )

        return processed_blocks_container.block_groups, processed_blocks_container.blocks

    async def _process_single_blockgroup_html(
        self,
        block_group: BlockGroup,
        record_name: str,
        *,
        allow_remote_fetch: bool,
    ) -> Tuple[List[BlockGroup], List[Block]]:
        """
        Process a single block group's HTML data into blocks.

        Mirrors ``_process_single_blockgroup`` but uses the HTML parser.
        Images should already be base64-inlined by the connector; any remaining
        remote URLs are fetched as a safety net.
        """
        html_data = block_group.data
        if not html_data or not isinstance(html_data, str):
            raise ValueError(
                f"BlockGroup {block_group.index} has no valid HTML data"
            )

        _, html_parser = self._group_parsers(allow_remote_fetch=allow_remote_fetch)
        if not html_parser:
            raise ValueError("HTML parser is not configured")
        html_content = await _html_pass(html_parser, "clean_html", html_data)

        caption_map: Dict[str, str] = {}
        modified_html, images = await offload_if_large(
            html_parser.extract_and_replace_images, html_content
        )

        if images:
            image_parser = self.parsers.get(ExtensionTypes.PNG.value)
            if image_parser:
                urls_to_convert = [image["url"] for image in images]
                base64_urls = await image_parser.urls_to_base64(
                    urls_to_convert, allow_remote_fetch=allow_remote_fetch
                )
                for i, image in enumerate(images):
                    if base64_urls[i]:
                        caption_map[image["new_alt_text"]] = base64_urls[i]

                self.logger.debug(
                    f"Extracted {len(images)} images from HTML BlockGroup {block_group.index}, "
                    f"converted {len([u for u in base64_urls if u])} to base64"
                )

        processed_blocks_container = await html_parser.parse_to_blocks(
            modified_html,
            caption_map=caption_map or None,
            name=block_group.name or record_name,
        )

        self.logger.debug(
            f"Processed HTML BlockGroup {block_group.index}: "
            f"collected {len(processed_blocks_container.blocks)} blocks, "
            f"{len(processed_blocks_container.block_groups)} block_groups"
        )

        return processed_blocks_container.block_groups, processed_blocks_container.blocks

    def _calculate_index_shift_map(
        self,
        block_groups_with_index: List[BlockGroup],
        processing_results: Dict[int, Tuple[List[BlockGroup], List[Block]]]
    ) -> Dict[int, int]:
        """
        Calculate index shift mappings for block groups.

        Builds a map of original_index -> cumulative_shift_amount where
        cumulative_shift = sum of new_block_groups from all parents with index < original_index.

        Args:
            block_groups_with_index: List of block groups with valid indices
            processing_results: Map of parent_index -> (new_block_groups, new_blocks)

        Returns:
            Dictionary mapping original_index to shift amount
        """
        index_shift_map: Dict[int, int] = {}
        cumulative_shift = 0

        for bg in block_groups_with_index:
            original_index = bg.index
            index_shift_map[original_index] = cumulative_shift

            # If this block_group was processed, add its new block_groups to the shift
            if original_index in processing_results:
                num_new_block_groups = len(processing_results[original_index][0])
                cumulative_shift += num_new_block_groups

        return index_shift_map

    def _build_updated_blocks_container(
        self,
        block_containers: BlocksContainer,
        block_groups_with_index: List[BlockGroup],
        block_groups_without_index: List[BlockGroup],
        processing_results: Dict[int, Tuple[List[BlockGroup], List[Block]]],
        index_shift_map: Dict[int, int],
        initial_block_count: int
    ) -> BlocksContainer:
        """
        Build the final BlocksContainer with updated indices.

        Handles both:
        - BlockGroups with requires_processing=True: blocks from docling processing
        - BlockGroups with requires_processing=False: existing blocks from connector

        All blocks are assigned sequential indices in BlockGroup order.

        Args:
            block_containers: Original BlocksContainer
            block_groups_with_index: Block groups with valid indices
            block_groups_without_index: Block groups without indices
            processing_results: Map of parent_index -> (new_block_groups, new_blocks)
            index_shift_map: Map of original_index to shift amount
            initial_block_count: Initial count of blocks (unused, kept for compatibility)

        Returns:
            New BlocksContainer with processed blocks merged in
        """
        new_block_groups: List[BlockGroup] = []
        new_blocks: List[Block] = []
        processed_indices = set(processing_results.keys())

        # Group existing blocks by their original parent_index
        # (before any shifting is applied to BlockGroup indices)
        existing_blocks_by_parent: Dict[int, List[Block]] = {}
        for block in block_containers.blocks:
            parent_idx = block.parent_index
            if parent_idx is not None:
                if parent_idx not in existing_blocks_by_parent:
                    existing_blocks_by_parent[parent_idx] = []
                existing_blocks_by_parent[parent_idx].append(block)

        # Sort blocks within each parent group by their original index to maintain relative order
        for parent_idx in existing_blocks_by_parent:
            existing_blocks_by_parent[parent_idx].sort(
                key=lambda b: b.index if b.index is not None else float('inf')
            )

        # Track current block index for sequential assignment
        current_block_index = 0

        # Build new block_groups list and assign block indices in BlockGroup order
        for bg in block_groups_with_index:
            original_index = bg.index
            shift_amount = index_shift_map[original_index]
            final_index = original_index + shift_amount

            # Update block_group's index
            bg.index = final_index

            # Update parent_index if it references a shifted block_group
            if bg.parent_index is not None and bg.parent_index in index_shift_map:
                bg.parent_index += index_shift_map[bg.parent_index]

            # Update children.block_group_ranges references
            if bg.children and bg.children.block_group_ranges:
                shifted_indices = []
                for range_obj in bg.children.block_group_ranges:
                    for idx in range(range_obj.start, range_obj.end + 1):
                        if idx in index_shift_map:
                            shifted_indices.append(idx + index_shift_map[idx])
                        else:
                            shifted_indices.append(idx)
                # Reconstruct ranges from shifted indices
                bg.children.block_group_ranges = BlockGroupChildren.from_indices(
                    block_group_indices=shifted_indices
                ).block_group_ranges

            # Add the block_group to the result
            new_block_groups.append(bg)

            # Handle blocks for this BlockGroup
            if original_index in processed_indices:
                # Case 1: BlockGroup was processed by docling - use new blocks
                bg.requires_processing = False

                # Get processing results
                new_block_groups_list, new_blocks_list = processing_results[original_index]
                insertion_index = final_index + 1

                # Initialize children if needed
                if bg.children is None:
                    bg.children = BlockGroupChildren()

                # Clear existing block_ranges since we're replacing with processed blocks
                bg.children.block_ranges = []

                # First, assign indices to all blocks (docling gives proper order)
                # This ensures we know the final indices before updating nested block_group ranges
                block_start_index = current_block_index
                for new_block in new_blocks_list:
                    new_block.index = current_block_index

                    is_fragment = new_block.parent_block_index is not None

                    if is_fragment:
                        new_block.parent_block_index += block_start_index

                    if new_block.parent_index is None:
                        if not is_fragment:
                            new_block.parent_index = final_index
                    else:
                        new_block.parent_index = new_block.parent_index + insertion_index

                    new_blocks.append(new_block)

                    if not is_fragment and new_block.parent_index == final_index:
                        bg.children.add_block_index(new_block.index)

                    current_block_index += 1

                # Now assign indices to new block_groups and update their ranges
                # (ranges can now reference the correctly assigned block indices)
                for i, new_bg in enumerate(new_block_groups_list):
                    new_bg.index = insertion_index + i

                    # Set parent_index to parent's final index if not set
                    if new_bg.parent_index is None:
                        new_bg.parent_index = final_index
                    else:
                        # If parent_index exists, it's a relative index from docling
                        new_bg.parent_index = new_bg.parent_index + insertion_index

                    # Update children indices in the new block_group
                    # Since blocks are already assigned, shift ranges by block_start_index
                    if new_bg.children:
                        # Shift block_ranges (docling returns ranges relative to its output starting at 0)
                        for range_obj in new_bg.children.block_ranges:
                            range_obj.start += block_start_index
                            range_obj.end += block_start_index

                        # Shift block_group_ranges
                        for range_obj in new_bg.children.block_group_ranges:
                            range_obj.start += insertion_index
                            range_obj.end += insertion_index

                    new_block_groups.append(new_bg)

                    # Add to parent's children
                    bg.children.add_block_group_index(new_bg.index)

                bg.data = None

            elif original_index in existing_blocks_by_parent:
                # Case 2: BlockGroup has existing blocks from connector - reassign indices
                existing_blocks = existing_blocks_by_parent[original_index]

                # Initialize children if needed
                if bg.children is None:
                    bg.children = BlockGroupChildren()

                # Clear and rebuild block_ranges with new indices
                bg.children.block_ranges = []

                for block in existing_blocks:
                    # Update parent_index to the shifted BlockGroup index
                    block.parent_index = final_index

                    # Assign new sequential block index
                    block.index = current_block_index
                    new_blocks.append(block)

                    # Add to parent's children
                    bg.children.add_block_index(block.index)

                    current_block_index += 1

        # Append block_groups with None index at end
        new_block_groups.extend(block_groups_without_index)

        # Sort block_groups by index to ensure list position matches index value
        sorted_block_groups = sorted(
            new_block_groups,
            key=lambda bg: bg.index if bg.index is not None else float('inf')
        )

        # Sort blocks by index to ensure list position matches index value
        sorted_blocks = sorted(
            new_blocks,
            key=lambda b: b.index if b.index is not None else float('inf')
        )

        # Build final BlocksContainer
        return BlocksContainer(
            block_groups=sorted_block_groups,
            blocks=sorted_blocks
        )

    async def _process_blockgroups(
        self, block_containers: BlocksContainer, record_name: str, *, allow_remote_fetch: bool
    ) -> BlocksContainer:
        """
        Process BlockGroups with requires_processing=True via the markdown parser.

        Uses a functional approach:
        1. Process all BlockGroups that need processing, collecting results
        2. Calculate index mappings upfront
        3. Build new BlocksContainer in a single pass

        Args:
            block_containers: BlocksContainer to process
            record_name: Name of the record (for parser context)
            allow_remote_fetch: False for pushed content: a remote image is left out, never fetched

        Returns:
            BlocksContainer with processed blocks merged in
        """
        if not block_containers.block_groups:
            return block_containers

        # Separate block_groups with valid index from those with None index
        block_groups_with_index, block_groups_without_index = self._separate_block_groups_by_index(
            block_containers.block_groups
        )

        # Filter BlockGroups that need processing (already in sequence from connector)
        block_groups_to_process = [
            bg for bg in block_groups_with_index
            if bg.requires_processing and bg.data
        ]

        if not block_groups_to_process:
            self.logger.debug("No BlockGroups require processing")
            return block_containers

        self.logger.debug(
            f"Processing {len(block_groups_to_process)} BlockGroups"
        )

        # ========== PHASE 1: Process all BlockGroups and collect results ==========
        # Map: parent_index -> (new_block_groups, new_blocks)
        processing_results: Dict[int, Tuple[List[BlockGroup], List[Block]]] = {}
        initial_block_count = len(block_containers.blocks)

        md_parser, _ = self._group_parsers(allow_remote_fetch=allow_remote_fetch)
        if md_parser is None:
            raise ValueError("Markdown parser is not configured")

        for block_group in block_groups_to_process:
            try:
                if block_group.format == DataFormat.HTML:
                    new_block_groups, new_blocks = await self._process_single_blockgroup_html(
                        block_group, record_name, allow_remote_fetch=allow_remote_fetch
                    )
                else:
                    new_block_groups, new_blocks = await self._process_single_blockgroup(
                        block_group, record_name, md_parser, allow_remote_fetch=allow_remote_fetch
                    )

                # Store results for later merging
                processing_results[block_group.index] = (new_block_groups, new_blocks)

            except Exception:
                note(block_group=block_group.index)  # a section or table group, not a page
                # Stop processing if any BlockGroup fails
                raise

        if not processing_results:
            self.logger.debug("No BlockGroups were successfully processed")
            return block_containers

        # ========== PHASE 2: Calculate index mappings upfront ==========
        index_shift_map = self._calculate_index_shift_map(
            block_groups_with_index, processing_results
        )

        # ========== PHASE 3: Build new BlocksContainer in a single pass ==========
        result = self._build_updated_blocks_container(
            block_containers,
            block_groups_with_index,
            block_groups_without_index,
            processing_results,
            index_shift_map,
            initial_block_count
        )

        self.logger.debug(
            f"Processed {len(processing_results)} BlockGroups. "
            f"Total blocks: {len(result.blocks)}, "
            f"Total block_groups: {len(result.block_groups)}"
        )

        return result

    async def process_excel_document(
        self, recordName, recordId, version, source, orgId, excel_binary, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None, spool_handle: Optional[SpoolHandle] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process Excel document, yielding phase completion events.

        ``spool_handle`` is the record's spool file when its download was large: the load worker then opens it by
        path and ``excel_binary`` is not used. The caller keeps the handle until the load is done.
        """
        self.logger.debug(
            f"Starting Excel document processing for record: {recordId}"
        )

        try:
            self.logger.debug("Processing Excel content")
            # An org whose AI mode turns table summaries off indexes plain rows, with no model built or called.
            llm = None
            if await indexing_allows(TABLE_LLM, orgId):
                llm = await self._table_llm_or_none()
            parser = cast(ExcelParser, self.parsers[ExtensionTypes.XLSX.value])
            if not excel_binary and spool_handle is None:
                self.logger.debug(f"No Excel binary found for record: {recordId}")
                await self._mark_record(
                    recordId, ProgressStatus.EMPTY, event_type=event_type, prev_virtual_record_id=prev_virtual_record_id
                )
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
                return

            # Phase 1: Load workbook (no LLM calls), on a parser of its own —
            # self.parsers is shared by concurrent records.
            document_parser: ExcelParser = parser.new_document_parser()
            if spool_handle is not None:
                await asyncio.to_thread(document_parser.load_workbook_from_spool, spool_handle)
            else:
                await asyncio.to_thread(document_parser.load_workbook_from_binary, excel_binary)
            excel_binary = spool_handle = None

            # Signal parsing complete after workbook is loaded
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            # Phase 2: Create blocks (involves LLM calls for summaries)
            # The org's mode, not the table-summary setting: a cloud org may turn table summaries off too.
            private = (await indexing_mode(orgId)).private
            if llm is None:
                blocks_containers = await document_parser.create_blocks_plain(private=private)
            else:
                blocks_containers = await document_parser.create_blocks(llm, **({"private_mode": True} if private else {}))
            document_parser = None

            record_doc = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record_doc is None:
                raise RecordDeletedError(recordId)
            record = self._convert_record(record_doc)
            record.block_containers = blocks_containers
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)
            await self._note_row_cap(recordId, record_doc, blocks_containers)

            # Signal indexing complete
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))

            self.logger.debug("Excel processing completed successfully.")
        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def process_xls_document(
        self, recordName, recordId, version, source, orgId, xls_binary, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process XLS document, yielding phase completion events."""
        self.logger.debug(
            f"Starting XLS document processing for record: {recordId}"
        )

        try:
            # Convert XLS to XLSX binary
            xls_parser = self.parsers[ExtensionTypes.XLS.value]
            xlsx_binary = await xls_parser.convert_xls_to_xlsx_async(xls_binary)

            # Process the converted XLSX using the Excel parser
            async for event in self.process_excel_document(
                recordName, recordId, version, source, orgId, xlsx_binary, virtual_record_id, event_type, prev_virtual_record_id
            ):
                yield event
            self.logger.debug("XLS document processed successfully")

        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def process_delimited_document(
        self, recordName, recordId, file_binary, virtual_record_id, extension=None, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process delimited document (CSV/TSV), yielding phase completion events.

        Args:
            recordName (str): Name of the record
            recordId (str): ID of the record
            file_binary (bytes): Binary content of the delimited file (CSV/TSV)
            virtual_record_id (str): Virtual record ID
            extension (str): File extension type (defaults to CSV if None)
        """
        self.logger.debug(
            f"Starting delimited document processing for record: {recordId}"
        )

        try:
            # Initialize parser
            self.logger.debug("Processing delimited file content")
            if extension is None:
                parser = cast(CSVParser, self.parsers[ExtensionTypes.CSV.value])
            else:
                parser = cast(CSVParser, self.parsers[extension])

            # A Private AI mode reads a long table only up to the row cap; the cloud reads all of it.
            private = (await indexing_mode()).private
            # A workbook or PDF named .csv decodes to no rows and would read as an empty file: refused here.
            text = delimited_text(file_binary, extension or ExtensionTypes.CSV.value, private=private)

            # The org bound to the work (this path has no org argument): an AI mode that turns table summaries off
            # indexes plain rows, with no model built or called.
            llm = None
            if await indexing_allows(TABLE_LLM):
                llm = await self._table_llm_or_none()

            # A large file is read, and its tables found, in a parse worker
            # process: both steps hold the GIL, so a thread would not free the loop.
            in_worker = parse_pool.should_offload(len(file_binary))
            if in_worker:
                tables = await parser.read_tables_in_worker(text, recordName)
                has_rows = tables is not None
            else:
                try:
                    all_rows = await offload_if_large(
                        parser.read_raw_rows, io.StringIO(text), sized_arg=file_binary
                    )
                    self.logger.debug(f"Successfully parsed delimited file. Rows: {len(all_rows)}")
                except Exception as e:
                    self.logger.warning(f"Failed to read rows from delimited file {recordId}: {error_text(e)}")
                    all_rows = None
                has_rows = bool(all_rows)

            if not has_rows:
                self.logger.debug(f"Delimited file could not be read or is empty for record: {recordId}. Setting indexing status to EMPTY.")

                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
                await self._mark_record(
                    recordId, ProgressStatus.EMPTY, event_type=event_type, prev_virtual_record_id=prev_virtual_record_id
                )

                return

            self.logger.debug("Delimited file result processed")

            # Detect multiple tables
            if not in_worker:
                tables = await offload_if_large(
                    parser.find_tables_in_csv, all_rows, sized_arg=file_binary
                )
            self.logger.debug(f"Detected {len(tables)} table(s) in delimited file")
            # A Private mode indexes the first rows of a very long table: each row is a passage to embed.
            if private:
                cap_tables(tables, table_row_cap())

            record_doc = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record_doc is None:
                raise RecordDeletedError(recordId)
            record = self._convert_record(record_doc)
            record.virtual_record_id = virtual_record_id

            # Signal parsing complete after delimited file is parsed (before LLM block creation)
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            # Process all tables using unified multi-table logic
            self.logger.debug(f"Processing {len(tables)} table(s)")
            if llm is None:
                # Every row of every table becomes a block: off the event loop, as the file's own parse is.
                block_containers = await asyncio.to_thread(parser.build_plain_blocks, tables, private=private)
            else:
                block_containers = await parser.get_blocks_from_csv_with_multiple_tables(tables, llm)

            record.block_containers = block_containers

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)
            await self._note_row_cap(recordId, record_doc, block_containers)

            # Signal indexing complete
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))

            self.logger.debug("Delimited file processing completed successfully")

        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def _note_row_cap(self, record_id: str, record_doc: Mapping[str, Any], container: BlocksContainer) -> None:
        """Say on the record which tables the row cap cut ("Indexed the first N of M rows"), or drop a cap note an
        earlier version of the file left. Best effort: the record is indexed either way."""
        note = row_cap_note(container.block_groups)
        if note is None and not is_row_cap_note(record_doc.get(INDEXING_NOTE_FIELD)):
            return
        try:
            await self.graph_provider.update_node(record_id, CollectionNames.RECORDS.value, {INDEXING_NOTE_FIELD: note})
        except Exception as exc:
            self.logger.warning("Could not note the row cap on %s: %s", record_id, type(exc).__name__)

    async def _mark_record(
        self, record_id, indexing_status: ProgressStatus, reason: str | None = None,
        extra_fields: Mapping[str, Any] | None = None,
        *, event_type: str | None = None, prev_virtual_record_id: str | None = None,
    ) -> None:
        """Write the record's final status. ``extra_fields`` are merged into the same single write (and win over the
        derived fields), so a caller can land further fields together with the status.

        For EMPTY, pass the event's type and the VRID it kept for a diff: an update that empties
        a record reconciled in place still has its old vectors under that VRID, and they go first.
        """
        record = await self.graph_provider.get_document(
                        record_id, CollectionNames.RECORDS.value
                    )
        if not record:
            raise DocumentProcessingError(
                "Record not found in database",
                doc_id=record_id,
            )
        timestamp = get_epoch_timestamp_in_ms()
        status_update: dict[str, Any] = {
            "indexingStatus": indexing_status.value,
            **indexed_copy_fields(indexing_status),
            "processingStartedAt": None,
            "isDirty": False,
            "lastIndexTimestamp": timestamp,
            "extractionStatus": ProgressStatus.EMPTY.value,
            "lastExtractionTimestamp": timestamp,
            **chain_end_fields(indexing_status.value),
        }
        if indexing_status == ProgressStatus.EMPTY:
            status_update["reason"] = ""
            status_update.update(indexed_checksum_fields(record_id))
        elif reason is not None:
            status_update["reason"] = reason
        if indexing_status == ProgressStatus.FAILED:
            status_update["failedAt"] = timestamp
        # The parsing-service path writes parsingStatus=IN_PROGRESS before it
        # dispatches. Left there with processingStartedAt cleared, the record
        # reads as a crashed parse and stale recovery republishes it for ever.
        if record.get("parsingStatus") == ProgressStatus.IN_PROGRESS.value:
            status_update["parsingStatus"] = indexing_status.value
        if extra_fields:
            status_update.update(extra_fields)

        swap = keep_old_copy.current_swap(record_id) if indexing_status == ProgressStatus.EMPTY else None
        if swap is not None and getattr(self.sink_orchestrator, "swap", None) is not None:
            # An empty result replaces the indexed copy: the record moves to the (empty) new copy and the old one is released after
            # the grace, as the flag-off order deletes it at the start. Without this the record stays on the old copy for good.
            success = await self.sink_orchestrator.swap.commit_document(record, swap, shape_status_write(status_update))
        else:
            if indexing_status == ProgressStatus.EMPTY and prev_virtual_record_id and not store_only_active():
                await drop_previous_vectors_of_emptied_record(
                    graph_provider=self.graph_provider,
                    pipeline=self.indexing_pipeline,
                    orchestrator=self.sink_orchestrator,
                    doc=record,
                    virtual_record_id=prev_virtual_record_id,
                    event_type=event_type,
                )
            fields = shape_status_write(status_update)
            if follows_its_content(record.get("connectorName")):
                success = await write_end(self.graph_provider, record_id, fields)
            elif indexing_status == ProgressStatus.EMPTY:
                success = await run_copy.write_while_held(self.graph_provider, record_id, fields)
            else:
                success = await self.graph_provider.update_node(record_id, CollectionNames.RECORDS.value, fields)
        if not success:
            self.logger.warning(
                "Failed to update indexing status for record %s - record may not exist",
                record_id,
            )
            return

    async def process_html_document(
        self, recordName, recordId, version, source, orgId, html_binary, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None,
        *, allow_remote_fetch: bool = True,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process HTML document, yielding phase completion events.

        ``allow_remote_fetch=False`` leaves remote images unfetched (an email's, whose sender
        would learn it was opened).
        """
        self.logger.debug(
            f"Starting HTML document processing for record: {recordId}"
        )

        try:
            # Convert binary to string
            if isinstance(html_binary, bytes):
                html_content = html_binary.decode("utf-8")
            else:
                html_content = html_binary

            html_content = html_content.strip()

            if not html_content:
                try:
                    await self._mark_record(
                        recordId, ProgressStatus.EMPTY, event_type=event_type, prev_virtual_record_id=prev_virtual_record_id
                    )
                    self.logger.debug("HTML processing completed - empty content.")
                    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))
                    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
                    return
                except IndexingError:
                    raise
                except Exception as e:
                    raise DocumentProcessingError(
                        "Error updating record status: " + str(e),
                        doc_id=recordId,
                        details={"error": str(e)},
                    ) from e

            # Before the block below, which reads the page as text when the parser refuses it: a failed graph read is no refusal.
            may_fetch, pushed = await self._fetch_rules(recordId)
            note_parse("html")
            try:
                # Use the unified HTML parser interface
                self.logger.debug("Processing HTML content")
                html_content = await asyncio.to_thread(fit_inline_images, html_content)
                html_parser = self.parsers[ExtensionTypes.HTML.value]
                allow_remote_fetch = allow_remote_fetch and may_fetch
                if pushed:
                    _, html_parser = self._group_parsers(allow_remote_fetch=False)
                html_content = await _html_pass(html_parser, "clean_html", html_content)
                html_content = await _html_pass(html_parser, "replace_relative_image_urls", html_content)

                # Extract image URLs and convert to base64 (mirrors the Markdown flow)
                caption_map: Dict[str, str] = {}
                images_note: str | None = None
                modified_html, images = await offload_if_large(
                    html_parser.extract_and_replace_images, html_content
                )

                if images:
                    image_parser = self.parsers[ExtensionTypes.PNG.value]
                    urls_to_convert = [image["url"] for image in images]
                    base64_urls = await image_parser.urls_to_base64(
                        urls_to_convert, allow_remote_fetch=allow_remote_fetch
                    )

                    for i, image in enumerate(images):
                        if base64_urls[i]:
                            caption_map[image["new_alt_text"]] = base64_urls[i]
                    # Where remote images are not fetched at all, a full address would not have helped.
                    if allow_remote_fetch:
                        images_note = unaddressed_images_note(images, base64_urls)

                    self.logger.debug(
                        f"Extracted {len(images)} images from HTML, "
                        f"converted {len([u for u in base64_urls if u])} to base64"
                    )

                block_containers = await html_parser.parse_to_blocks(
                    modified_html,
                    caption_map=caption_map if caption_map else None,
                    name=recordName,
                )
                # Otherwise held through the whole sink, with every image in the page.
                del html_content, modified_html, images, caption_map
            except Exception as parse_error:
                # ``is_content_rejection`` keeps every IndexingError out except a plain DocumentProcessingError (a
                # reader such as Docling refusing the content).
                if not is_content_rejection(parse_error):
                    raise
                # A page the HTML reader cannot take is still text worth searching.
                raw = bytes(html_binary) if isinstance(html_binary, (bytes, bytearray)) else str(html_binary).encode("utf-8")
                text = await read_text(raw, recordName)
                if not text:
                    raise
                async for event in self._read_as_text(
                    recordName, recordId, text, virtual_record_id, "html", event_type, prev_virtual_record_id, parse_error,
                ):
                    yield event
                return

            if images_note:
                await self._note_unreadable_pages(recordId, [], note=images_note)

            # Signal parsing complete
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            record = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record is None:
                raise RecordDeletedError(recordId)
            record = self._convert_record(record)

            record.block_containers = block_containers
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)

            # Signal indexing complete
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))

            self.logger.debug("HTML processing completed successfully.")

        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def process_msg_document(
        self, recordName: str, recordId: str, version: int, source: str, orgId: str, msg_binary: bytes | str,
        virtual_record_id: str, event_type: str | None = None, prev_virtual_record_id: str | None = None,
        extension: str = "msg", *, redact_secrets: bool = False,
    ) -> AsyncGenerator[PipelineEvent, None]:
        """A mail file (.msg or .eml), read as the HTML page of its headers, body and attachment list. ``redact_secrets``
        masks secrets in the decoded text, which the scan of the file's bytes cannot see."""
        content = msg_binary.encode("utf-8") if isinstance(msg_binary, str) else bytes(msg_binary)
        note_parse(extension)
        try:
            # A damaged file raises UnreadableFileError, which comes back from the worker intact.
            html = await asyncio.to_thread(
                parse_pool.run_blocking, MAIL_TO_HTML[extension], content, redact_secrets,
                label=recordName, size=len(content), timeout=MSG_PARSE_TIMEOUT_SECONDS, kind=ParseKind.TEXT,
            )
        except UnreadableFileError as unreadable:
            # Not a real mail: indexed as the text it is when it decodes as text, else the file's own reason stands.
            text = await read_text(content, recordName) if is_content_rejection(unreadable) else None
            if text is None:
                raise
            async for event in self._read_as_text(
                recordName, recordId, text, virtual_record_id, extension, event_type, prev_virtual_record_id, unreadable,
            ):
                yield event
            return
        content = msg_binary = None
        async for event in self.process_html_document(
            recordName, recordId, version, source, orgId, html, virtual_record_id, event_type,
            prev_virtual_record_id, allow_remote_fetch=False,
        ):
            yield event

    async def process_libreoffice_document(
        self, recordName: str, recordId: str, version: int, source: str, orgId: str, binary: bytes,
        input_ext: str, virtual_record_id: str, event_type: str | None = None,
        prev_virtual_record_id: str | None = None,
    ) -> AsyncGenerator[PipelineEvent, None]:
        """A word-processing file LibreOffice converts to DOCX (.odt, .rtf), read as that DOCX."""
        try:
            docx = await convert_with_libreoffice(bytes(binary), input_ext, "docx")
        except LibreOfficeCouldNotReadFileError as exc:
            raise UnreadableFileError(input_ext, damaged_file_reason(input_ext)) from exc
        binary = None
        async for event in self.process_docx_document(
            recordName, recordId, version, source, orgId, io.BytesIO(docx), virtual_record_id, event_type,
            prev_virtual_record_id,
        ):
            yield event

    async def process_plain_text_document(
        self, recordName: str, recordId: str, text_binary: bytes | str, virtual_record_id: str,
        event_type: str | None = None, prev_virtual_record_id: str | None = None, *, source_lines: bool = False,
    ) -> AsyncGenerator[PipelineEvent, None]:
        """A log or configuration file, already capped and decoded to UTF-8, as plain text blocks.

        ``source_lines``: a repository data file read as its own lines (``packs_source_lines``). Its blocks are marked as code
        text, so the vector store packs whole lines into pieces; as prose, every line would be a sentence point of its own.
        """
        data_format = DataFormat.CODE if source_lines else DataFormat.TXT
        try:
            text = text_binary.decode("utf-8") if isinstance(text_binary, (bytes, bytearray)) else str(text_binary)
            text_binary = None
            if not text.strip():
                await self._mark_record(
                    recordId, ProgressStatus.EMPTY, event_type=event_type, prev_virtual_record_id=prev_virtual_record_id
                )
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
                return
            if parse_pool.should_offload(len(text)):
                block_containers = await parse_pool.submit(
                    plain_text_to_blocks, text, data_format, label=recordName, size=len(text), kind=ParseKind.TEXT,
                )
            else:
                block_containers = await asyncio.to_thread(plain_text_to_blocks, text, data_format)
            text = None

            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            record = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record is None:
                raise RecordDeletedError(recordId)
            record = self._convert_record(record)
            record.block_containers = block_containers
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            await self._pipeline().apply(ctx)

            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def process_epub_document(
        self,
        recordName: str,
        recordId: str,
        version: int,
        source: str,
        orgId: str,
        epub_binary: bytes,
        virtual_record_id: str,
        event_type: str | None = None,
        prev_virtual_record_id: str | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Process an EPUB book as the HTML document its chapters make up."""
        self.logger.debug(f"Starting EPUB document processing for record: {recordId}")
        try:
            book = await asyncio.to_thread(read_epub, epub_binary)
        except ParseError as e:
            # DocumentProcessingError is what marks a file failure as final;
            # a bare ParseError would be retried as if it were an outage.
            raise DocumentProcessingError(e.message, doc_id=recordId, details=e.details) from e
        async for event in self.process_html_document(
            recordName, recordId, version, source, orgId, book.to_html(), virtual_record_id, event_type, prev_virtual_record_id
        ):
            yield event

    async def process_mdx_document(
        self, recordName: str, recordId: str, version: str, source: str, orgId: str, mdx_content, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process MDX document, yielding phase completion events.

        Args:
            recordName (str): Name of the record
            recordId (str): ID of the record
            version (str): Version of the record
            source (str): Source of the record
            orgId (str): Organization ID
            mdx_content (str): Content of the MDX file
        """
        self.logger.debug(
            f"Starting MDX document processing for record: {recordId}"
        )

        # Convert MDX to MD using our parser
        parser = self.parsers[ExtensionTypes.MDX.value]
        md_content = await asyncio.to_thread(parser.convert_mdx_to_md, mdx_content)

        # Process the converted markdown content
        async for event in self.process_md_document(
            recordName, recordId, md_content, virtual_record_id, event_type, prev_virtual_record_id
        ):
            yield event

    async def process_md_document(
        self, recordName, recordId, md_binary, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process Markdown document, yielding phase completion events."""
        self.logger.debug(
            f"Starting Markdown document processing for record: {recordId}"
        )

        try:
            # Convert binary to string
            if isinstance(md_binary, bytes):
                md_content = md_binary.decode("utf-8")
            else:
                md_content = md_binary

            markdown = md_content.strip()

            if markdown is None or markdown == "":
                try:
                    await self._mark_record(
                        recordId, ProgressStatus.EMPTY, event_type=event_type, prev_virtual_record_id=prev_virtual_record_id
                    )
                    self.logger.debug("HTML processing completed successfully using markdown conversion.")
                    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))
                    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
                    return
                except IndexingError:
                    raise
                except Exception as e:
                    raise DocumentProcessingError(
                        "Error updating record status: " + str(e),
                        doc_id=recordId,
                        details={"error": str(e)},
                    ) from e

            # Initialize Markdown parser
            self.logger.debug("Processing Markdown content")
            markdown = await asyncio.to_thread(fit_inline_images, markdown)
            parser = self.parsers[ExtensionTypes.MD.value]
            allow_remote_fetch, pushed = await self._fetch_rules(recordId)
            if pushed:
                parser, _ = self._group_parsers(allow_remote_fetch=False)

            # Each regex pass over a large document is one C call that holds
            # the GIL, so a thread would not keep the event loop turning.
            if parse_pool.should_offload(len(markdown)):
                modified_markdown, images = await parse_pool.submit(
                    extract_and_replace_images, markdown, label=recordName, size=len(markdown),
                    kind=ParseKind.TEXT,
                )
            else:
                modified_markdown, images = await offload_if_large(
                    parser.extract_and_replace_images, markdown
                )
            caption_map = {}

            # Collect all image URLs
            urls_to_convert = [image["url"] for image in images]
            base64_urls: list[str | None] = []

            # Convert URLs to base64 if there are any images
            if urls_to_convert:
                image_parser = self.parsers[ExtensionTypes.PNG.value]
                base64_urls = await image_parser.urls_to_base64(urls_to_convert, allow_remote_fetch=allow_remote_fetch)

                # Create caption map with base64 URLs
                for i, image in enumerate(images):
                    if base64_urls[i]:
                        caption_map[image["new_alt_text"]] = base64_urls[i]

            block_containers = await parser.parse_to_blocks(
                modified_markdown,
                caption_map=caption_map or None,
                name=recordName,
            )
            images_note = await offload_if_large(
                unaddressed_images_note, images, base64_urls, modified_markdown, sized_arg=modified_markdown,
            )
            # Otherwise held through the whole sink, with every image in the document.
            del md_content, markdown, modified_markdown, images, caption_map, base64_urls
            if images_note:
                await self._note_unreadable_pages(recordId, [], note=images_note)

            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            record = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record is None:
                raise RecordDeletedError(recordId)
            record = self._convert_record(record)

            record.block_containers = block_containers
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)

            # Signal indexing complete
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))

            self.logger.debug("MD processing completed successfully")
            return
        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def _lookup_code_file_path(self, record_id: str) -> Optional[str]:
        """Read filePath from the codeFiles node when the event omits it."""
        try:
            doc = await self.graph_provider.get_document(
                record_id, CollectionNames.CODE_FILES.value
            )
            return (doc or {}).get("filePath")
        except Exception as e:
            self.logger.warning(f"Could not read filePath for {record_id}: {error_text(e)}")
            return None

    async def _skip_code_file(
        self, record_name: str, record_id: str, size_bytes: int, cause: str, reason: str | None,
        *, org_id: str, virtual_record_id: str | None,
    ) -> AsyncGenerator[PipelineEvent, None]:
        """Mark a repository file as not indexed, with the reason people see."""
        self.logger.debug(
            f"Not indexing {record_id} ({size_bytes} bytes): {cause}; marking as not supported"
        )
        # A store-only run never touched the code graph or what is stored, so it has nothing to take back.
        if not store_only_active():
            await self._drop_code_blocks(record_id)
            swap = keep_old_copy.current_swap(record_id, virtual_record_id) if virtual_record_id else None
            if swap is None:
                await self._release_skipped_content(org_id, record_id, virtual_record_id)
            else:
                # Refused after a replacement copy was started: the record still names the old copy, and the running record
                # holds the pending one. The pending field goes first (so no holder keeps that copy), then both copies go.
                cleared = await self.graph_provider.update_node_fields_if_match(
                    record_id, CollectionNames.RECORDS.value, {}, {PENDING_VIRTUAL_RECORD_ID: swap.new_vrid},
                    unset=[PENDING_VIRTUAL_RECORD_ID],
                )
                if not cleared:
                    raise IndexingError(
                        "The record changed while its refused replacement copy was being released; the event is retried",
                        details={"record_id": record_id},
                    )
                keep_old_copy.end_swap()
                try:
                    await self._release_skipped_content(org_id, record_id, swap.old_vrid)
                finally:  # a failed old-copy release must not keep the refused new copy
                    await self.indexing_pipeline.release_abandoned_virtual_record(org_id, swap.new_vrid)
        await self._mark_record(record_id, ProgressStatus.FILE_TYPE_NOT_SUPPORTED, reason=reason)
        note(outcome="skipped", reason="code_file_skipped")
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))

    async def _release_skipped_content(
        self, org_id: str, record_id: str, virtual_record_id: str | None
    ) -> None:
        """Remove the vectors and stored content a now-skipped file had indexed.

        Its last version (possibly unredacted) stayed searchable. Detached
        first: both purges keep whatever a record still references, so a twin
        sharing the VRID keeps its content. Raises, like the block drop.
        """
        if not virtual_record_id:
            return
        fenced = leaving_vrid(self.graph_provider, record_id, virtual_record_id, self.logger) if scope_fields_enabled() else contextlib.nullcontext()
        # The cleanup runs inside the fence: the detach is durable once it is written, and a retry no longer has the id to clean up with.
        async with fenced as write:
            if write:
                await write.renew()      # before the write that matters, and before each long step: a body past its lease would be recovered while it runs
            detached = await run_copy.write_while_held(self.graph_provider, record_id, {"virtualRecordId": None})
            if not detached:
                raise DocumentProcessingError(
                    "Failed to detach the virtual record of a skipped file", doc_id=record_id
                )
            if write:
                await write.renew()
            # One awaited release under the copy's guard: points, stored content, then the mapping row.
            await self.indexing_pipeline.release_abandoned_virtual_record(org_id, virtual_record_id)

    async def _drop_code_blocks(self, record_id: str) -> None:
        """Remove a code file's previous blocks when it no longer has any.

        A file emptied, made unparseable or skipped kept the blocks of its last
        version, and the edge builder went on resolving calls into code that no
        longer exists. Raises, like the projection: the status written next
        would otherwise claim a state the graph does not have.
        """
        if store_only_active():
            return
        await drop_code_file_blocks(self.graph_provider, record_id, self.logger)

    async def project_code_blocks_to_graph(
        self,
        *,
        record_id: str,
        org_id: str,
        record_group_id: str | None,
        connector_id: str | None,
        record_name: str,
        file_path: str | None = None,
        language: str | None = None,
        content: bytes | None = None,
        block_containers: BlocksContainer | None = None,
        propagate_failure: bool = False,
    ) -> None:
        """Write a code file's blocks to the graph, carrying their unresolved
        cross-file references for the corpus edge pass to resolve later.

        Every indexing path has to reach this. The blob and the vectors are keyed
        by virtualRecordId and dedupe safely; these nodes are keyed by record and
        do not, so any path that skips this leaves the file searchable but absent
        from the code graph.

        Callers holding a parsed container pass it; the duplicate path passes raw
        ``content`` and pays for a parse instead.

        Swallows failures by default -- the blocks are already searchable and the
        edge pass can be re-run. Callers that run this *before* the record is
        marked COMPLETED pass ``propagate_failure=True``: there, silently losing
        the blocks would let the edge builder resolve the repo against a symbol
        table the file is missing from, which yields wrong edges rather than
        absent ones.
        """
        if not code_graph_switch.CODE_GRAPH_ENABLED or store_only_active():
            return
        try:
            if not file_path:
                file_path = await self._lookup_code_file_path(record_id)
            file_path = file_path or record_name
            if language is None:
                language = detect_language(record_name) or detect_language(file_path)
            if not language:
                return

            if block_containers is None:
                if not content:
                    return
                block_containers = await self.parsers[
                    ExtensionTypes.CODE.value
                ].parse_to_blocks_off_loop(content, record_name, file_path, language)
            if block_containers is None or (block_containers.blocks and not any(
                b.code_metadata for b in (*block_containers.blocks, *block_containers.block_groups)
            )):
                await self._drop_code_blocks(record_id)  # its code reader gave up on it: no symbols, or plain lines
                return

            await write_code_file_blocks_to_graph(
                graph_provider=self.graph_provider,
                context=BlockProjectionContext(
                    org_id=org_id,
                    record_id=record_id,
                    record_group_id=record_group_id,
                    connector_id=connector_id,
                    language=language,
                    file_path=file_path,
                ),
                block_containers=block_containers,
                logger=self.logger,
            )
        except Exception as projection_error:
            self.logger.error(
                f"Failed to project code blocks to graph for {record_id}: {error_text(projection_error)}"
            )
            if propagate_failure:
                raise

    async def process_code_document(
        self, recordName, recordId, code_binary, virtual_record_id, extension=None,
        file_path: Optional[str] = None,
        event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process a source file, or any file from a code repository.

        Source with a grammar becomes code blocks and a data file goes to the
        parser for its format. Anything else is read as text; for a repository
        file that is capped at the code size limit, and generated files are
        skipped (see ``plan_code_file``).
        """
        self.logger.debug(f"Starting code document processing for record: {recordId}")

        try:
            if isinstance(code_binary, str):
                code_binary = code_binary.encode("utf-8")

            record = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record is None:
                raise RecordDeletedError(recordId)
            record_doc = record
            repository_file = is_judged_by_name(record)
            # A repository's text and data files keep their lines: the Markdown and structured readers rewrite them.
            repository_connector = is_repository_connector(record.get("connectorName"))
            as_lines = repository_connector and not is_document_name(recordName)
            record = convert_record_dict_to_record(record)

            # Preserve the repo-relative path so block metadata remains unique
            # when different directories contain files with the same basename.
            if not file_path:
                file_path = await self._lookup_code_file_path(recordId)
            file_path = file_path or recordName

            plan = await plan_repository_code(
                self.graph_provider, self.config_service, recordId, record_doc, recordName, file_path, extension, code_binary,
                repository_connector=repository_connector,
            )

            if plan.route is CodeFileRoute.SKIP:
                async for event in self._skip_code_file(
                    recordName, recordId, len(code_binary), plan.skip_cause.value, plan.skip_reason,
                    org_id=record.org_id, virtual_record_id=virtual_record_id,
                ):
                    yield event
                return

            if plan.route is CodeFileRoute.DELIMITED:
                self.logger.debug(f"{recordId} is a data file; reading it as {plan.parser.upper()}")
                async for event in self.process_delimited_document(
                    recordName, recordId, code_binary, virtual_record_id,
                    extension=plan.parser,
                    event_type=event_type, prev_virtual_record_id=prev_virtual_record_id,
                ):
                    yield event
                return

            if as_lines and repository_file and plan.route is CodeFileRoute.STRUCTURED \
                    and (skip := repository_text_skip(code_binary)) is not None:
                # A data file read as lines is held to the limits any repository text file has: the structured reader had its own.
                async for event in self._skip_code_file(
                    recordName, recordId, len(code_binary), skip.skip_cause.value, skip.skip_reason,
                    org_id=record.org_id, virtual_record_id=virtual_record_id,
                ):
                    yield event
                return

            if as_lines and plan.route in (CodeFileRoute.STRUCTURED, CodeFileRoute.TEXT):
                self.logger.debug(f"{recordId} is a repository file with no code grammar; indexing its lines")
                async for event in self.process_plain_text_document(
                    recordName, recordId, decode_text(code_binary), virtual_record_id,
                    event_type, prev_virtual_record_id, source_lines=packs_source_lines(recordName),
                ):
                    yield event
                return

            if plan.route is CodeFileRoute.STRUCTURED:
                self.logger.debug(f"{recordId} is a data file; reading it as {plan.parser.upper()}")
                async for event in self.process_structured_document(
                    recordName, recordId, code_binary, virtual_record_id,
                    extension=plan.parser,
                    event_type=event_type, prev_virtual_record_id=prev_virtual_record_id,
                ):
                    yield event
                return

            if plan.route is CodeFileRoute.TEXT:
                self.logger.debug(
                    f"No code grammar for {recordId}; falling back to text parsing"
                )
                # A parsed upload grown past the code size limit lands here: its last version's symbols must go.
                await self._drop_code_blocks(recordId)
                # Source is plain text: as Markdown, a picture its text mentions would be downloaded.
                text_events = self.process_md_document(
                    recordName=recordName,
                    recordId=recordId,
                    md_binary=decode_text(code_binary),
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                    prev_virtual_record_id=prev_virtual_record_id,
                ) if is_document_name(recordName) else self.process_plain_text_document(
                    recordName, recordId, decode_text(code_binary), virtual_record_id,
                    event_type, prev_virtual_record_id, source_lines=packs_source_lines(recordName),
                )
                async for event in text_events:
                    yield event
                return

            parser = self.parsers[ExtensionTypes.CODE.value]
            block_containers = await parser.parse_to_blocks_off_loop(
                code_binary, recordName, file_path, plan.parser
            )

            if block_containers is None and len(code_binary) > code_parser_engine.MAX_FILE_SIZE_BYTES:
                async for event in self._skip_code_file(
                    recordName, recordId, len(code_binary), "too_large",
                    text_file_too_large(
                        len(code_binary),
                        code_parser_engine.MAX_FILE_SIZE_BYTES,
                        repository_file=repository_file,
                    ),
                    org_id=record.org_id, virtual_record_id=virtual_record_id,
                ):
                    yield event
                return

            if block_containers is None and plan.symbols_only:
                # A generated file is never embedded: one the code graph cannot hold is not indexed at all. Not "too large": the
                # size refusal is above, and this one is a timeout, a missing grammar or too many definitions.
                async for event in self._skip_code_file(
                    recordName, recordId, len(code_binary), SkipCause.TOO_LARGE.value, GENERATED_NOT_PARSED,
                    org_id=record.org_id, virtual_record_id=virtual_record_id,
                ):
                    yield event
                return

            if block_containers is None:
                # Too many definitions for the code graph, syntax its grammar cannot get through in time, or no
                # grammar build: still searchable, just not as graph nodes.
                self.logger.debug(
                    f"{recordId} cannot be read as code for the code graph; indexing it as text"
                )
                await self._drop_code_blocks(recordId)
                async for event in self.process_plain_text_document(
                    recordName, recordId, decode_text(code_binary), virtual_record_id,
                    event_type, prev_virtual_record_id, source_lines=True,
                ):
                    yield event
                return

            if not block_containers.blocks and not block_containers.block_groups:
                await self._drop_code_blocks(recordId)
                await self._mark_record(
                    recordId, ProgressStatus.EMPTY, event_type=event_type, prev_virtual_record_id=prev_virtual_record_id
                )
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
                return

            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            # Before the pipeline, which marks the record COMPLETED. That status
            # is what tells the edge builder the repo has drained, so a file
            # carrying it while its blocks are still missing gets the whole repo
            # resolved against a symbol table it does not appear in -- wrong
            # edges, not missing ones. Everything between the two used to run in
            # that gap: extraction, re-upload, re-embed, graph enrichment.
            await self.project_code_blocks_to_graph(
                record_id=recordId,
                org_id=record.org_id,
                record_group_id=record.record_group_id,
                connector_id=record.connector_id,
                record_name=recordName,
                file_path=file_path,
                language=plan.parser,
                block_containers=block_containers,
                propagate_failure=True,
            )

            record.block_containers = block_containers
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            if plan.symbols_only:
                mark_generated(block_containers)
                ctx.settings = {**ctx.settings, SYMBOLS_ONLY: True}
            pipeline = self._pipeline()
            await pipeline.apply(ctx)

            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
            self.logger.debug("Code processing completed successfully")
            return
        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def process_txt_document(
        self, recordName, recordId, version, source, orgId, txt_binary, virtual_record_id, recordType, connectorName, origin, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process TXT document, yielding phase completion events."""
        self.logger.debug(
            f"Starting TXT document processing for record: {recordId}"
        )

        try:
            async for event in self.process_md_document(
                recordName=recordName,
                recordId=recordId,
                md_binary=decode_text(txt_binary),
                virtual_record_id=virtual_record_id,
                event_type=event_type,
                prev_virtual_record_id=prev_virtual_record_id,
            ):
                yield event
            self.logger.debug("TXT processing completed successfully")
            return
        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def process_pptx_document(
        self, recordName, recordId, version, source, orgId, pptx_binary, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None, spool_handle: Optional[SpoolHandle] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process PPTX document, yielding phase completion events.

        Args:
            recordName (str): Name of the record
            recordId (str): ID of the record
            version (str): Version of the record
            source (str): Source of the document
            orgId (str): Organization ID
            pptx_binary (bytes): Binary content of the PPTX file
            spool_handle: The record's spool file, when its download was large: Docling then reads the file by its
                path and ``pptx_binary`` is not used. The caller keeps the handle until the parse is done.
        """
        self.logger.debug(
            f"Starting PPTX document processing for record: {recordId}"
        )

        try:
            # Initialize PPTX parser
            self.logger.debug("Processing PPTX content")

            processor = self.docling_processor

            # Phase 1: Parse document with Docling (no LLM calls)
            if not recordName.lower().endswith(".pptx"):
                recordName = f"{recordName}.pptx"
            conv_res = await (processor.parse_document(recordName, pptx_binary) if spool_handle is None else processor.parse_spooled(recordName, spool_handle))
            pptx_binary = spool_handle = None

            # Signal parsing complete after Docling parsing
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            # Phase 2: Create blocks (involves LLM calls for tables)
            block_containers = mark_slides(await processor.create_blocks(conv_res))
            conv_res = None

            record = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record is None:
                raise RecordDeletedError(recordId)
            record = self._convert_record(record)
            record.block_containers = block_containers
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)

            # Signal indexing complete
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))

            self.logger.debug("PPTX processing completed successfully using docling")
            return
        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def process_ppt_document(
        self, recordName, recordId, version, source, orgId, ppt_binary, virtual_record_id, event_type: Optional[str] = None, prev_virtual_record_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process PPT document, yielding phase completion events.

        Args:
            recordName (str): Name of the record
            recordId (str): ID of the record
            version (str): Version of the record
            source (str): Source of the document
            orgId (str): Organization ID
            ppt_binary (bytes): Binary content of the PPT file
        """
        self.logger.debug(
            f"Starting PPT document processing for record: {recordId}"
        )
        parser = self.parsers[ExtensionTypes.PPT.value]
        ppt_result = await parser.convert_ppt_to_pptx_async(ppt_binary)
        async for event in self.process_pptx_document(
            recordName, recordId, version, source, orgId, ppt_result, virtual_record_id, event_type, prev_virtual_record_id
        ):
            yield event

    async def process_sql_structured_data(
        self, recordName: str, recordId: str, json_content: bytes, virtual_record_id: str,
        record_type: str = "SQL_TABLE", event_type: str = None, prev_virtual_record_id: Optional[str] = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process SQL Table or View data, yielding phase completion events.

        Uses SQLTableParser or SQLViewParser to create:
        - 1 block group containing DDL/schema metadata (useful for text-to-SQL context)
        - 1 block per data row as children of the block group

        For update events on reconciliation-enabled types, performs incremental
        indexing using content hashes instead of full re-index.

        Args:
            recordName (str): Name of the record (table/view name)
            recordId (str): ID of the record
            json_content (bytes): JSON content with table/view metadata
            virtual_record_id (str): Virtual record ID for indexing
            record_type (str): Either "SQL_TABLE" or "SQL_VIEW"
            event_type (str): Event type (newRecord, updateRecord, etc.)
        """
        self.logger.debug(f"Starting {record_type} processing for record: {recordId}")
        
        try:
            # Get the appropriate parser based on record type
            if record_type == "SQL_TABLE":
                parser = self.parsers.get(ExtensionTypes.SQL_TABLE.value)
            elif record_type == "SQL_VIEW":
                parser = self.parsers.get(ExtensionTypes.SQL_VIEW.value)
            else:
                self.logger.error(f"Unknown record type: {record_type}")
                await self._mark_record(recordId, ProgressStatus.FAILED)
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
                return
            
            if not parser:
                self.logger.error(f"No parser found for {record_type}")
                await self._mark_record(recordId, ProgressStatus.FAILED)
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
                return
            
            # Create a file-like stream from the JSON content
            if isinstance(json_content, bytes):
                file_stream = io.BytesIO(json_content)
            else:
                file_stream = io.BytesIO(json_content.encode("utf-8"))
            
            # Parse using the dedicated SQL parser (handles DDL, rows, etc.)
            block_containers = parser.parse_stream(file_stream)
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            if not block_containers.block_groups and not block_containers.blocks:
                self.logger.debug(f"No content to index for {record_type}: {recordId}")
                await self._mark_record(
                    recordId, ProgressStatus.EMPTY, event_type=event_type, prev_virtual_record_id=prev_virtual_record_id
                )
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
                return
            
            self.logger.debug(f"Created {len(block_containers.block_groups)} block group(s) and {len(block_containers.blocks)} block(s) for {record_type}: {recordId}")
            
            # Get record from database
            record = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record is None:
                raise RecordDeletedError(recordId)
            
            record = self._convert_record(record)
            record.block_containers = block_containers
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)
            
            # Signal indexing complete
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
            
            self.logger.debug(f"{record_type} processing completed successfully for: {recordId} ({len(block_containers.block_groups)} block group(s), {len(block_containers.blocks)} block(s))")
            
        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

    async def _note_unreadable_pages(self, recordId: str, pages: list[int], note: str | None = None) -> None:
        """Say on the record which pages OCR could not read whole (or *note*); marked fresh so the end of the run keeps it."""
        self.__dict__.setdefault("fallback_noted", set()).add(recordId)
        try:
            await self.graph_provider.update_node(
                recordId, CollectionNames.RECORDS.value, {"indexingNote": note or unreadable_pages_note(pages)},
            )
        except Exception as exc:
            platform_events.emit("record.parse_note.write_failed", site="in_process")
            self.logger.warning(
                "parse.note_write_failed",
                extra={"record_id": recordId, "error_type": type(exc).__name__},
            )

    async def _read_as_text(
        self, recordName: str, recordId: str, text: str, virtual_record_id: str, extension: str,
        event_type: Optional[str], prev_virtual_record_id: Optional[str], rejection: BaseException,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Index *text* (a file's bytes a typed reader rejected) as plain text, and note on the record that it was."""
        record_text_fallback(extension, extension, rejection)
        self.__dict__.setdefault("fallback_noted", set()).add(recordId)
        async for event in self.process_plain_text_document(
            recordName, recordId, text, virtual_record_id, event_type, prev_virtual_record_id,
        ):
            if event.event == IndexingEvent.INDEXING_COMPLETE:
                try:
                    await self.graph_provider.update_node(
                        recordId, CollectionNames.RECORDS.value, {"indexingNote": indexed_as_text_note(extension)},
                    )
                except Exception as exc:
                    self.logger.warning("Could not note that %s was indexed as text: %s", recordId, type(exc).__name__)
            yield event

    async def process_structured_document(
        self,
        recordName: str,
        recordId: str,
        file_content: bytes | str | dict | list,
        virtual_record_id: str,
        extension: str,
        event_type: Optional[str] = None,
        prev_virtual_record_id: Optional[str] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Process a JSON or YAML file using its registered parser."""
        self.logger.debug(f"Starting {extension.upper()} processing for record: {recordId}")

        try:
            parser = self.parsers.get(extension)
            if not parser:
                self.logger.error(f"No parser found for extension: {extension}")
                await self._mark_record(recordId, ProgressStatus.FAILED)
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
                return

            if isinstance(file_content, (dict, list)):
                # A dict or list has no cheap size, so ``offload_if_large`` always hops for it.
                file_content = await offload_if_large(_dumps_payload, file_content)
            elif isinstance(file_content, str):
                file_content = file_content.encode("utf-8")

            note_parse(extension)
            try:
                result = await parser.parse(file_content, recordName)
            except ParseError as e:
                # Whitespace, or a YAML file of comments only: nothing to index, as for an empty text file.
                if e.code == ParseErrorCode.EMPTY_CONTENT:
                    result = None
                elif is_content_rejection(e) and (text := await read_text(bytes(file_content), recordName)) is not None:
                    # Text the typed parser rejects is indexed as the text it is, as the parsing service does.
                    async for event in self._read_as_text(
                        recordName, recordId, text, virtual_record_id, extension, event_type, prev_virtual_record_id, e,
                    ):
                        yield event
                    return
                else:
                    raise
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=recordId))

            block_containers = result.block_container if result is not None else None
            # A top-level {} or [] parses to one group with no blocks: nothing to index either.
            if block_containers is None or not block_containers.blocks:
                self.logger.debug(f"No content to index for {extension}: {recordId}")
                await self._mark_record(
                    recordId, ProgressStatus.EMPTY, event_type=event_type, prev_virtual_record_id=prev_virtual_record_id
                )
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
                return

            self.logger.debug(
                f"Created {len(block_containers.block_groups)} block group(s) "
                f"and {len(block_containers.blocks)} block(s) for {extension}: {recordId}"
            )

            record = await self.graph_provider.get_document(
                recordId, CollectionNames.RECORDS.value, raise_on_error=True
            )
            if record is None:
                raise RecordDeletedError(recordId)

            record = self._convert_record(record)
            record.block_containers = block_containers
            record.virtual_record_id = virtual_record_id

            ctx = self._create_transform_context(record, event_type, prev_virtual_record_id)
            pipeline = self._pipeline()
            await pipeline.apply(ctx)

            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=recordId))
            self.logger.debug(f"{extension.upper()} processing completed for: {recordId}")

        except IndexingError:
            raise
        except Exception as e:
            raise DocumentProcessingError(
                f"Failed to process document: {str(e)}",
                doc_id=recordId,
                details={"error": str(e)},
            ) from e

