import asyncio
import base64
import contextlib
import dataclasses
import json
import logging
from collections.abc import AsyncGenerator, Mapping
from concurrent.futures.process import BrokenProcessPool
from contextlib import aclosing
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from app import platform_events
from app.agents.agent_loop.cancellation.policy import CancelRequester
from app.agents.agent_loop.cancellation.registry import (
    RunCancellationRegistry,
    RunOwner,
)
from app.agents.agent_loop.cancellation.validation import validate_run_id
from app.agents.agent_loop.error_classification import classify_exception
from app.agents.agent_loop.node_features import chat_features
from app.agents.agent_loop.prompt_cache.principal import cache_principal
from app.agents.agent_loop.protocol import AGUIEventType, frame, resolve_protocol
from app.agents.agent_loop.protocol.stream_collector import collect_stream_outcome
from app.agents.agent_loop.skills.graph_store import (
    erase_session_learned_skills,
    erase_session_skill_candidates,
)
from app.agents.agent_loop.steering import STEER_REGISTRY, SteeredInput
from app.agents.agent_loop.stream_bridge import run_chat_stream
from app.agents.agent_loop.turn_log import log_turn_end
from app.agents.chat_modes import resolve_chat_mode_policy
from app.agents.chat_modes.policy import (
    AgentCapabilities,
    ChatModePolicy,
    resolve_agent_policy,
)
from app.agents.chat_modes.private_mode import (
    ChatProfile,
    chat_profile,
    private_mode_policy,
)
from app.agents.chat_modes.setup import enrich_chat_identity
from app.api.middlewares.auth import (
    connection_limit,
    may_receive_measurement_frames,
    require_scopes,
    require_service_token,
)
from app.api.middlewares.identified_caller import (
    require_identified_caller,
    require_live_person,
)
from app.api.middlewares.token_policy import token_lacks_scope
from app.config import file_types
from app.config.configuration_service import ConfigurationService
from app.config.constants.ai_models import validate_reasoning_effort
from app.config.constants.arangodb import CollectionNames, Connectors
from app.config.constants.service import OAuthScopes, TokenScopes, config_node_constants
from app.containers.query import QueryAppContainer
from app.core.org_context import bound_org_id, org_of, spawn_in_request
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.harness.legacy.errors import ResolvedTurnRefused
from app.harness.legacy.resolved_request import resolved_turn_for, with_resolved_stages
from app.harness.legacy.resolved_turn import ResolvedTurn
from app.models.blocks import (
    Block,
    BlocksContainer,
    BlockType,
    CitationMetadata,
    DataFormat,
)
from app.models.record_convert import convert_record_dict_to_record
from app.modules.agents.caller_policy import guard_agent_route
from app.modules.agents.chat_extension import get_chat_extension
from app.modules.agents.privacy.ledger import with_unopened_provenance
from app.modules.parsers import parse_pool
from app.modules.parsers.parse_pool import ParseWorkerError
from app.modules.parsers.parse_pool_lanes import interactive_parsing
from app.modules.parsers.pdf.pdf_inspection import needs_ocr_and_page_count
from app.modules.parsers.pdf.pdf_rasterizer import (
    render_all_pages_as_png,
)
from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from app.modules.retrieval.filter_schema import validate_request_filters
from app.modules.retrieval.result_provenance import read_provenance
from app.modules.retrieval.retrieval_service import RetrievalService
from app.modules.retrieval.selection_scope import (
    SelectionTooLargeError,
    outside_connection,
)
from app.modules.retrieval.turn_filters import (
    TURN_TIME_RANGE_KEY,
    request_turn_time_range,
    validate_turn_dates,
)
from app.modules.transformers.blob_storage import BlobStorage
from app.modules.transformers.graphdb import GraphDBTransformer
from app.modules.transformers.sink_orchestrator import (
    SinkOrchestrator,
    collecting_late_writes,
)
from app.modules.transformers.transformer import (
    IMAGE_DESCRIPTION_BUDGET_S,
    TransformContext,
)
from app.schedules.firing import scheduled_turn
from app.services.artifact_registry.access import (
    SHARED_VERSION,
    is_direct_share,
    reader_edge,
)
from app.services.artifact_registry.copies import (
    COPY_LIMIT,
    ArtifactCopier,
    CopyRequest,
)
from app.services.artifact_registry.erasure import ArtifactEraser
from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.registry import ArtifactRegistryService
from app.services.artifact_registry.viewer_access import artifact_viewer_access
from app.services.cache.invalidation_hooks import notify_principals_changed
from app.services.chat_attachments import documents, presentations
from app.services.chat_attachments.abandoned import (
    CarriedLookupError,
    NodeCarriedLookup,
    recorded_uploaders,
)
from app.services.chat_attachments.cancelled import (
    UploadMarker,
    UploadMarkerError,
    begin_upload,
)
from app.services.chat_attachments.erasure import ERASE_PAGE as ATTACHMENT_ERASE_PAGE
from app.services.chat_attachments.erasure import (
    AttachmentEraser,
    AttachmentRef,
    list_unsent,
)
from app.services.chat_attachments.uploads import (
    AttachmentFile,
    Uploader,
    UploaderKind,
    attachment_documents,
    attachment_record_doc,  # noqa: F401 - the upload route's record, read by its tests here
    mark_sent,
    recorded_uploader,
    uploads_tracked,
    write_attachment_graph,
)
from app.services.featureflag.platform_settings import (
    PLATFORM_SETTINGS_KEY,
    is_user_context_enabled,
)
from app.services.graph_db.interface.graph_db_provider import (
    ACCESS_CHECK_READ_TIMEOUT_SECONDS,
    IGraphDBProvider,
)
from app.services.model_identity.boundary import (
    UNATTRIBUTED_SERVICE,
    principal_from_request_user,
)
from app.services.model_identity.principal import Principal, service_principal
from app.services.model_identity.runtime import assert_identity_allowed, call_scope
from app.services.model_identity.workload import Workload
from app.services.opik_traces import SAFE_ID_PATTERN as OPIK_SAFE_ID_PATTERN
from app.services.opik_traces import erase_conversation_traces, opik_trace_store
from app.services.org_erasure import ORG_ERASE_PAGE, erase_org_page
from app.services.parsing.interface import ParseError
from app.services.resource_governor.kinds import ParseKind
from app.services.storage_documents import parse_upload_limit
from app.services.vector_db.org_delete import count_fixed_name_points
from app.services.vector_db.symbol_unit_kind import (
    NOT_READY_MESSAGE as SCOPE_NOT_READY_MESSAGE,
)
from app.services.vector_db.symbol_unit_kind import is_backfilled as symbol_units_marked
from app.utils.attachment_mime_types import (
    DELIMITED_MIME_TYPES,
    DOCX_MIME_TYPES,
    PRESENTATION_MIME_TYPES,
    SPREADSHEET_MIME_TYPES,
    SUPPORTED_ATTACHMENT_MIME_TYPES,
    TEXT_ATTACHMENT_MIME_TYPES,
)
from app.utils.attachment_utils import is_chat_attachment, keep_accessible_attachments
from app.utils.cloud_identity import (
    CloudIdentityError,
    CloudIdentityUnavailableError,
)
from app.utils.concurrency import gather_with_concurrency
from app.utils.email_domain import domain_from_email
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.entity_vector_store import (  # noqa: F401 - warm_up is imported from here by query_main
    load_entity_vector_store,
    warm_up_entity_vector_store,
)
from app.utils.error_class import error_text, log_failure, mark_error
from app.utils.image_utils import downscale_to_limits
from app.utils.llm import (
    LLM_MISSING_FOR_CHAT,
    LLMNotConfiguredError,
    LLMUnavailableError,
    ModelNotAllowedError,
    build_chat_model,
)
from app.utils.logging_fields import log_event
from app.utils.streaming import create_sse_event
from app.utils.time_conversion import UserTimeZone, get_epoch_timestamp_in_ms
from app.utils.time_ordered_id import new_time_ordered_id
from app.utils.user_errors import EXCEL_TOO_LARGE
from app.utils.user_lookup import (
    await_or_503,
    get_caller_user,
    get_document_or_503,
    get_user_or_503,
)
from app.utils.user_messages import action_failed
from app.utils.validation_messages import validation_error_text

DEFAULT_CONTEXT_LENGTH = 128000
logger = logging.getLogger(__name__)
OCR_IMAGE_PAGE_CAP = 30
# Pages of one PDF attached to a chat message. This bounds the memory one upload can use:
# the layout parse holds every page it reads. It is not a promise about time: on a busy
# host a file near the cap can still run past _CHAT_ATTACHMENT_UPLOAD_BUDGET_S, and the
# user is then told it took too long (_attachment_too_slow).
CHAT_PDF_PAGE_CAP = 50

router = APIRouter()

# Pydantic models
class ChatQuery(BaseModel):
    query: str
    limit: int | None = 50
    previousConversations: list[dict] = []
    # What the conversation so far read (FG2): its messages' labels joined by Node; absent, nobody vouches for it.
    historyLabel: dict[str, Any] | None = None
    # The records the answers in it used (`recordIds`) and whether they are all named (`complete`); absent, not known.
    sourcesGiven: dict[str, Any] | None = None
    # The turn is given none of the chat's earlier turns, though it has some: nor is it told of their files (`told_files`).
    thisRunFilesOnly: bool = False
    filters: dict[str, Any] | None = None
    retrievalMode: str | None = "HYBRID"
    quickMode: bool | None = False
    # New fields for multi-model support
    modelKey: str | None = None  # e.g., "uuid-of-the-model"
    modelName: str | None = None  # e.g., "gpt-4o-mini", "claude-3-5-sonnet", "llama3.2"
    chatMode: str | None = "internal_search"  # "quick", "analysis", "deep_research", "creative", "precise"
    # "none" | "low" | "medium" | "high" | "max" — forwarded to the LLM factory's
    # reasoning_effort param; absent/None means no explicit override (the LLM
    # factory applies DEFAULT_REASONING_EFFORT for reasoning-capable models).
    reasoningEffort: str | None = None
    mode: str | None = "json"  # "json" for full metadata, "simple" for answer only
    timezone: UserTimeZone = None  # IANA timezone id from the client (e.g., "America/New_York")
    currentTime: str | None = None  # ISO 8601 datetime string from the client
    conversationId: str | None = None  # Passed by Node.js layer for background task tracking
    # The person a service caller relays (a chat bot's user). Only keeps that person's provider prompt cache apart
    # from the others it relays (``cache_principal``); never the run's identity or its access.
    callerEmail: str | None = None
    # Author-set instructions from the Project this conversation is linked
    # to (Node `ProjectService.buildContext`). Additive — rendered as its
    # own prompt section, never merged into system_prompt/instructions.
    projectInstructions: str | None = Field(default=None, max_length=8000)
    # The project those instructions came from (Node `applyProjectScope`): an
    # answer given them is labelled with it, so only people who can open the
    # project read that answer.
    projectId: str | None = None
    attachments: list[dict[str, Any]] = []
    # AG-UI is the only supported SSE wire protocol. This field is
    # accepted but ignored — `resolve_protocol` always returns "agui".
    protocol: str | None = None
    # Per-request capability toggles for agent mode (both paths).
    # When absent defaults to both enabled, preserving existing behavior.
    agentCapabilities: dict[str, Any] | None = None
    # TEMPORARY token-savings experiment — see `RecordIdShortener` in
    # `utils/chat_helpers.py`. Opt-in and disabled by default: short "R<n>"
    # labels are only valid for the request that minted them, so callers
    # that rely on record ids surviving across turns should leave this off.
    enableRecordIdShortening: bool = False
    # Opt-in measurement surface for evaluation clients: streams CUSTOM
    # `retrieval_context` frames naming the records and blocks that reached
    # the model, plus a `run_usage` frame. No effect on the answer.
    includeRetrievalContext: bool = False
    # "short": a search waits at most `KEYWORD_SEARCH_SHORT_WAIT_SECS` for the
    # keyword (grep) pattern match once its semantic results are in, and keeps
    # what it found by then. For callers that would rather answer sooner, such
    # as agents calling chat over MCP. Ignored under HIGH_ACCURACY_MODE.
    # Absent or "full": waits for all of it, as before.
    keywordSearchBudget: Literal["short", "full"] | None = None
    # Experiment: "summary" searches a code file by its record-summary point alone (no per-symbol
    # points); other records are searched as usual. Absent or "units": every point, as before.
    codeVectorScope: Literal["units", "summary"] | None = None
    # The turn's date bounds on the source's own created / last-updated date ("YYYY-MM-DD" or an ISO 8601
    # datetime with an offset): the prefetch, `search`, the timeline search and `find_records` stay inside
    # them (`TURN_TIME_RANGE_KEY`).
    createdAfter: str | None = Field(default=None, max_length=64)
    createdBefore: str | None = Field(default=None, max_length=64)
    modifiedAfter: str | None = Field(default=None, max_length=64)
    modifiedBefore: str | None = Field(default=None, max_length=64)
    # Stop Generation: client-generated UUID identifying this run, so a
    # later `POST /chat/cancel {runId}` can target it. Absent for callers
    # that predate this field or don't need cancellation (the agent loop
    # generates one itself — see `stream_bridge.py`).
    runId: str | None = None
    # The chat's ACL version from Node (always present on Node requests).
    # Keys the chat-content access cache; absent means "do not cache".
    aclVersion: int | None = None
    # Set by Node for a project-scoped chat (see `applyProjectScope`,
    # project-context.ts). When true and the effective `filters` carry no
    # apps/kb, `get_accessible_virtual_record_ids` returns no records instead
    # of falling back to "search everything the user can access" — an empty
    # project scope must stay empty, never widen. Threaded into `filters`
    # below rather than passed as a separate retrieval parameter.
    strictScope: bool = False
    # Set by Node for a project-scoped chat whose turn selects below app level:
    # the project's own sources (`{"apps": [...]}`), which the selected record
    # groups, folders and records must lie in. Node builds it from the project and
    # never copies it from the client's request. It only narrows the turn: a body
    # that names other sources, or leaves it out, reaches no record beyond the
    # caller's own access, as in a chat outside any project.
    allowedFilters: dict[str, Any] | None = None

    _validate_reasoning_effort = field_validator("reasoningEffort")(validate_reasoning_effort)
    _validate_filters = field_validator("filters")(validate_request_filters)
    _validate_run_id = field_validator("runId")(validate_run_id)
    _validate_turn_dates = model_validator(mode="after")(validate_turn_dates)


class CancelRunRequest(BaseModel):
    """Body of `POST /chat/cancel`. One endpoint for both assistant
    (`/chat/stream`) and agent (`/{agent_id}/chat/stream`) runs — the
    registry is keyed by `runId` alone, not by which route created it.

    `conversationId` is Node's already-ownership-checked path param,
    forwarded so the registry can reject a `runId` that is real and owned
    by this same user/org but was registered under a DIFFERENT
    conversation (see `RunOwner.conversation_id`). Optional only so an
    older/rolling-deploy Node build without this field still gets the
    pre-existing user/org check rather than a hard 400.
    """

    runId: str
    conversationId: str | None = None

    _validate_run_id = field_validator("runId")(validate_run_id)


class SteerRunRequest(BaseModel):
    """Body of `POST /chat/steer`: a question the user sent while run `runId` was answering.
    `conversationId` is Node's already-checked path param, as in `CancelRunRequest`."""

    runId: str
    conversationId: str | None = None
    clientMessageId: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=20_000)

    _validate_run_id = field_validator("runId")(validate_run_id)


class AttachmentUploadItem(BaseModel):
    fileName: str
    mimeType: str
    size: int
    contentBase64: str


class AttachmentUploadRequest(BaseModel):
    conversationId: str | None = None
    attachments: list[AttachmentUploadItem]


_BodyT = TypeVar("_BodyT", bound=BaseModel)


async def _parse_body(
    request: Request, model: type[_BodyT], problem: str, *, max_bytes: int | None = None,
) -> _BodyT:
    """The JSON body as ``model``, or a 400 naming each refused field and rule, never the value sent.

    With *max_bytes*, a body past it is refused with a 413 as soon as it is seen to be, before it is held whole.
    """
    try:
        if max_bytes is not None and isinstance(request, Request):
            body = json.loads(await _read_body(request, max_bytes))
        else:  # a stand-in request with no ASGI stream to read
            body = await request.json()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON in request body")
    try:
        return model.model_validate(body)
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=f"{problem}: {validation_error_text(e)}") from e


async def _read_body(request: Request, max_bytes: int) -> bytes:
    too_large = HTTPException(
        status_code=413,
        detail="These attachments are too large to upload together. Attach fewer or smaller files.",
    )
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise too_large
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > max_bytes - len(body):
            raise too_large
        body += chunk
    return bytes(body)


def _build_pdf_image_blocks(png_pages: list[bytes]) -> BlocksContainer:
    blocks: list[Block] = []
    for idx, png_bytes in enumerate(png_pages):
        data_uri = f"data:image/png;base64,{base64.b64encode(png_bytes).decode('utf-8')}"
        blocks.append(
            Block(
                index=idx,
                type=BlockType.IMAGE,
                format=DataFormat.BASE64,
                data={"uri": data_uri},
                citation_metadata=CitationMetadata(page_number=idx + 1),
            )
        )
    return BlocksContainer(blocks=blocks, block_groups=[])


# Limits for the copy of an uploaded image kept in its parsed record, which is
# what the model reads and what every later turn replays. The stored file stays
# as uploaded; the model's own per-image limits still apply when it is sent.
_RECORD_IMAGE_MAX_LONG_EDGE_PX = 2048
_RECORD_IMAGE_MAX_BYTES = 1024 * 1024


def _build_image_blocks(file_content: bytes, mime_type: str) -> BlocksContainer:
    mime_lower = mime_type.lower()
    if mime_lower in ("image/jpeg", "image/jpg"):
        media_type = "image/jpeg"
    else:
        media_type = "image/png"
    data_uri = downscale_to_limits(
        f"data:{media_type};base64,{base64.b64encode(file_content).decode('utf-8')}",
        max_long_edge_px=_RECORD_IMAGE_MAX_LONG_EDGE_PX,
        max_bytes=_RECORD_IMAGE_MAX_BYTES,
    )
    block = Block(
        index=0,
        type=BlockType.IMAGE,
        format=DataFormat.BASE64,
        data={"uri": data_uri},
        citation_metadata=CitationMetadata(page_number=1),
    )
    return BlocksContainer(blocks=[block], block_groups=[])


async def _build_text_blocks(file_content: bytes) -> BlocksContainer:
    """Parse a plain-text or markdown file into a BlocksContainer using the default MarkdownParser."""
    from app.modules.parsers.markdown.markdown_it_parser import MarkdownItParser
    from app.modules.parsers.text_decoding import decode_text
    parser = MarkdownItParser()
    return await parser.parse_to_blocks(decode_text(file_content).strip())


async def _private_ai_mode(config_service: ConfigurationService, org_id: str | None) -> bool:
    """Whether ``org_id`` runs a Private AI mode, for how a spreadsheet attachment is read. A mode that cannot be
    read reads the attachment as before: nothing is sent anywhere on either path."""
    from app.ai_mode.runtime import shared_resolver

    try:
        return (await shared_resolver(config_service).resolve_for_chat(org_id or "")).private
    except Exception:  # the cloud reading is the safe default here
        logger.info("chat.attachment.ai_mode_unread")
        return False


async def _build_excel_blocks(
    file_content: bytes,
    file_name: str,
    config_service: ConfigurationService,
    *,
    private: bool = False,
) -> BlocksContainer:
    """Parse an XLSX file into blocks without LLM enrichment (chat upload path). ``private``: a Private AI mode
    reads each sheet by its layout and its cells as shown, as indexing does."""
    from app.modules.parsers.excel.excel_parser import ExcelParser

    parser = ExcelParser(logger=logger, config_service=config_service)
    await asyncio.to_thread(parser.load_workbook_from_binary, file_content)
    return await parser.create_blocks_lightweight(max_rows=_CHAT_ATTACHMENT_MAX_TABLE_ROWS, private=private)


async def _build_csv_blocks(
    file_content: bytes,
    file_name: str,
    config_service: ConfigurationService,
    mime_type: str,
    *,
    private: bool = False,
) -> BlocksContainer:
    """Parse a CSV/TSV file into blocks without LLM enrichment, capped at max rows."""
    from app.modules.parsers.csv.csv_parser import CSVParser

    delimiter = "\t" if mime_type.lower() == "text/tab-separated-values" else ","
    # Extension-based fallback when MIME is generic but filename says .tsv.
    if delimiter == "," and Path(file_name).suffix.strip().lower() == ".tsv":
        delimiter = "\t"
    parser = CSVParser(config_service=config_service, delimiter=delimiter)
    return await parser.parse_to_blocks_lightweight(
        file_content, max_rows=_CHAT_ATTACHMENT_MAX_TABLE_ROWS, private=private,
    )


_FALSE_PARAM_VALUES = frozenset({"false", "0", "no", "off"})


def send_user_info_param(request: Request) -> bool:
    """``?sendUserInfo=`` as a bool. Query values are strings, and the prompt builders only drop the caller's
    name, email and organisation on ``False``. Off when any value (the parameter may repeat) is a false value;
    absent or any other value keeps the default (on)."""
    values = request.query_params.getlist("sendUserInfo")
    return not any(str(value).strip().lower() in _FALSE_PARAM_VALUES for value in values)


# Dependency injection functions
async def get_retrieval_service(request: Request) -> RetrievalService:
    container: QueryAppContainer = request.app.container
    return await container.retrieval_service()


async def get_graph_provider(request: Request) -> IGraphDBProvider:
    """Get graph provider from app.state or container"""
    if hasattr(request.app.state, 'graph_provider'):
        return request.app.state.graph_provider
    container: QueryAppContainer = request.app.container
    return await container.graph_provider()


async def get_config_service(request: Request) -> ConfigurationService:
    container: QueryAppContainer = request.app.container
    return container.config_service()


async def get_run_cancellation_registry(request: Request) -> RunCancellationRegistry:
    container: QueryAppContainer = request.app.container
    return container.run_cancellation_registry()


async def _selected_model_key(
    config_service: ConfigurationService, model_key: str | None, model_name: str | None,
) -> str | None:
    """The key of the model this turn runs, for its budget: the entry `get_llm_for_chat` builds, with the same
    selection and fallbacks (a key, else a name, else the default; an unmatched one falls back to the default too).
    None reads as the default model: no selection, or none configured (which the build refuses)."""
    if model_key is None and model_name is None:
        # `get_model_config`'s own test for no selection: an empty name is a name that matches nothing.
        return None
    selected, _ = await get_model_config(config_service, model_key, model_name)
    key = selected.get("modelKey")
    return key if isinstance(key, str) and key else None


def _without_disabled_search(policy: ChatModePolicy, raw_caps: object) -> ChatModePolicy:
    """``policy`` with no knowledge search when the caller turned internal search off, in any chat mode: an
    assistant's agent turn that an AI mode runs as a quick search keeps the capabilities it was sent with."""
    if isinstance(raw_caps, dict) and raw_caps.get("internalSearch") is False and policy.has_knowledge:
        return dataclasses.replace(policy, has_knowledge=False, prefetch_retrieval=False)
    return policy


def _turn_policy(policy: ChatModePolicy, raw_caps: object, profile: ChatProfile) -> ChatModePolicy:
    """The chat mode a turn runs as: the AI mode's adaptation first (it may turn a mode into a workspace search),
    then, in a Private mode, the caller's disabled internal search, which that adaptation never turns back on. Cloud
    keeps its contract: `agentCapabilities` is an agent-mode field (`resolve_agent_policy`)."""
    adapted = private_mode_policy(policy, profile)
    return _without_disabled_search(adapted, raw_caps) if profile.private else adapted


def _shaping_window(profile: ChatProfile, configured: int | None, capped: int) -> int | None:
    """The window the agent shapes the prompt for. A Private turn always gets its capped window, set or not, so an
    unknown local model is never shaped for the model table's default; cloud keeps the stored value (None: the
    table's)."""
    if profile.private:
        return capped
    return configured


async def get_model_config(config_service: ConfigurationService, model_key: str | None = None, model_name: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Get model configuration based on user selection or fallback to default

    Returns:
        Tuple of (model_config, ai_models_config) where:
        - model_config: The specific LLM configuration for the selected model. A key or name that is not set up gets the
          default model, and with none marked default the first one.
        - ai_models_config: The full AI models configuration object
    """

    def _find_config_by_default(configs: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Find config marked as default"""
        return next((config for config in configs if config.get("isDefault", False)), None)

    def _find_config_by_model_name(configs: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
        """Find config by model name in configuration.model field"""
        for config in configs:
            model_string = config.get("configuration", {}).get("model", "")
            model_names = [n.strip() for n in model_string.split(",") if n.strip()]
            if name in model_names:
                return config
        return None

    def _find_config_by_key(configs: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
        """Find config by modelKey"""
        return next((config for config in configs if config.get("modelKey") == key), None)

    # Get initial config. A store that cannot be reached raises (503): it is not "no model configured".
    ai_models = await config_service.get_config(
        config_node_constants.AI_MODELS.value, use_cache=True, raise_on_error=True,
    ) or {}
    llm_configs = ai_models.get("llm") or []

    # Search based on provided parameters
    if model_key is None and model_name is None:
        # Return default config
        if default_config := _find_config_by_default(llm_configs):
            return default_config, ai_models
    elif model_key is None and model_name is not None:
        # Search by model name
        if name_config := _find_config_by_model_name(llm_configs, model_name):
            return name_config, ai_models
    elif model_key is not None:
        # Search by model key
        if key_config := _find_config_by_key(llm_configs, model_key):
            return key_config, ai_models

    # Try fresh config if not found (only for model_key searches)
    if model_key is not None:
        new_ai_models = await config_service.get_config(
            config_node_constants.AI_MODELS.value,
            use_cache=False, raise_on_error=True,
        ) or {}
        llm_configs = new_ai_models.get("llm") or []
        if key_config := _find_config_by_key(llm_configs, model_key):
            return key_config, new_ai_models

    if not llm_configs:
        raise LLMNotConfiguredError(LLM_MISSING_FOR_CHAT)

    return _find_config_by_default(llm_configs) or llm_configs[0], ai_models

def chat_model_name(llm_config: dict[str, Any], model_key: str | None, model_name: str | None) -> str:
    """The model name a chat request runs on: the one asked for when the selected entry is that
    key and lists it, otherwise the entry's first name."""
    model_string = llm_config.get("configuration", {}).get("model")
    model_names = [name.strip() for name in model_string.split(",") if name.strip()]
    if model_key and model_name and llm_config.get("modelKey") == model_key and model_name in model_names:
        return model_name
    return model_names[0]


async def get_llm_for_chat(
    config_service: ConfigurationService,
    model_key: str = None,
    model_name: str = None,
    chat_mode: str = "internal_search",
    reasoning_effort: str | None = None,
) -> tuple[BaseChatModel, dict, dict]:
    """Get LLM instance based on user selection or fallback to default

    Returns:
        Tuple of (llm, model_config, ai_models_config) where:
        - llm: The initialized LLM instance
        - model_config: The specific LLM configuration for the selected model
        - ai_models_config: The full AI models configuration object
    """
    try:
        llm_config, ai_models_config = await get_model_config(config_service, model_key, model_name)
        if not llm_config:
            raise LLMNotConfiguredError(LLM_MISSING_FOR_CHAT)

        model_provider = llm_config.get("provider")
        llm = await build_chat_model(
            config_service, model_provider, llm_config, chat_model_name(llm_config, model_key, model_name),
            reasoning_effort,
        )
        return llm, llm_config, ai_models_config
    except (LLMNotConfiguredError, LLMUnavailableError, CloudIdentityError, CloudIdentityUnavailableError):
        # Already says what to do; the "Failed to initialize" prefix would only bury it.
        raise
    except Exception as e:
        raise ValueError(f"Failed to initialize LLM: {str(e)}") from e


# Shown when the chat model fails to start for a reason the classifier doesn't recognise.
CHAT_MODEL_START_FAILED = (
    "The selected AI model couldn't be started. Try another model, or ask a "
    "workspace admin to check it in Workspace → AI Models."
)


_ATTACHMENT_UNREADABLE_HINTS = {
    "image": "The image may be damaged or in a format we can't open. Save it as PNG or JPEG and attach it again.",
    "text": "Make sure it's a plain-text file, then attach it again.",
    "docx": "It may be damaged or password-protected. Save it again, or attach it as a PDF.",
    "spreadsheet": "It may be damaged or password-protected. Save it again, or attach it as a CSV.",
    "csv": "Check that it's a valid CSV or TSV file, then attach it again.",
    "pdf": "It may be damaged or password-protected. Save it again, or attach a different copy.",
    "upload": "Please attach it again.",
}


def _attachment_unreadable(file_name: str, kind: str) -> str:
    """The message a user sees when a chat attachment can't be read; the cause goes to the log."""
    return f"Couldn't read {file_name}. {_ATTACHMENT_UNREADABLE_HINTS[kind]}"


def _attachment_too_heavy(file_name: str) -> str:
    return (
        f"{file_name} is too large or complex to read right now, so it wasn't attached. "
        "Try again, or split it into smaller files and attach those."
    )


def _attachment_too_long(file_name: str, page_count: int) -> str:
    return (
        f"{file_name} has {page_count} pages, more than the {CHAT_PDF_PAGE_CAP} pages a PDF can have "
        "when attached to a message. Attach a part of it, or split it into smaller files."
    )


def _attachment_too_slow(file_name: str) -> str:
    return (
        f"{file_name} took too long to read, so it wasn't attached. "
        "Try again, attach fewer pages, or add it to a knowledge base."
    )


# Cap tabular chat-attachment context so large CSV/XLSX files don't blow the LLM window.
_CHAT_ATTACHMENT_MAX_TABLE_ROWS = 500

# One stalled vision call can run for minutes, and the upload must answer within its
# budget below. An image left undescribed still reaches a multimodal chat model.
_CHAT_ATTACHMENT_IMAGE_DESCRIPTION_BUDGET_S = 40

# The same limits as Node's upload routes, held here too: the internal route and a direct
# caller reach this service without passing them. Sizes are the decoded bytes, never the
# size a caller declares.
CHAT_ATTACHMENT_MAX_FILES = 10
CHAT_ATTACHMENT_MAX_BYTES = 5 * 1024 * 1024
# What one upload may carry in all: ten files at the general cap, or two decks.
CHAT_ATTACHMENT_MAX_REQUEST_BYTES = CHAT_ATTACHMENT_MAX_FILES * CHAT_ATTACHMENT_MAX_BYTES
# The JSON body that carries that much as base64, with room for the field names.
_CHAT_ATTACHMENT_MAX_BODY_BYTES = (CHAT_ATTACHMENT_MAX_REQUEST_BYTES * 4) // 3 + 1024 * 1024

# Reading the PDFs and describing images share this, so the upload answers
# before a proxy in front of the app gives up on it (60s on a load balancer,
# 100s on Cloudflare) and drops it without a status. A PDF still being read
# then fails with a message, its parse worker killed rather than left running.
_CHAT_ATTACHMENT_UPLOAD_BUDGET_S = 50


def _is_supported_attachment_mime(mime_type: str) -> bool:
    return mime_type.lower() in SUPPORTED_ATTACHMENT_MIME_TYPES


def _is_image_attachment(mime_type: str) -> bool:
    return mime_type.lower().startswith("image/")


def _is_text_attachment(mime_type: str) -> bool:
    return mime_type.lower() in TEXT_ATTACHMENT_MIME_TYPES


def _is_docx_attachment(mime_type: str) -> bool:
    return mime_type.lower() in DOCX_MIME_TYPES


def _is_spreadsheet_attachment(mime_type: str) -> bool:
    return mime_type.lower() in SPREADSHEET_MIME_TYPES


def _is_delimited_attachment(mime_type: str) -> bool:
    return mime_type.lower() in DELIMITED_MIME_TYPES


def _is_presentation_attachment(mime_type: str) -> bool:
    return mime_type.lower() in PRESENTATION_MIME_TYPES


def _attachment_max_bytes(mime_type: str) -> int:
    return file_types.chat_attachment_max_bytes().get(mime_type.lower(), CHAT_ATTACHMENT_MAX_BYTES)


def _attachment_too_large(file_name: str, max_bytes: int) -> str:
    return (
        f"{file_name} is larger than the {max_bytes // (1024 * 1024)} MB a file attached to a message can be. "
        "Attach a smaller file, or add it to a knowledge base."
    )


def _attachment_over_upload_limit(file_name: str, limit_bytes: int) -> str:
    return (
        f"{file_name} is larger than the {limit_bytes / (1024 * 1024):.4g} MB upload limit. "
        "Make it smaller or split it, then attach it again."
    )


def _attachment_extension(file_name: str, mime_type: str) -> str:
    suffix = Path(file_name).suffix.strip().lower()
    if suffix:
        return suffix.lstrip(".")
    mime_lower = mime_type.lower()
    if mime_lower == "application/pdf":
        return "pdf"
    if mime_lower in ("image/jpeg", "image/jpg"):
        return "jpg"
    if mime_lower == "image/png":
        return "png"
    if mime_lower == "text/plain":
        return "txt"
    if mime_lower == "text/markdown":
        return "md"
    if mime_lower == "text/mdx":
        return "mdx"
    if mime_lower in DOCX_MIME_TYPES:
        return "docx"
    if mime_lower in SPREADSHEET_MIME_TYPES:
        return "xlsx"
    for chat_type in file_types.chat_attachment_types():
        if mime_lower in (mime.lower() for mime in chat_type.mimes):
            return chat_type.extensions[0]
    if mime_lower == "text/csv":
        return "csv"
    if mime_lower == "text/tab-separated-values":
        return "tsv"
    return "bin"







class _AttachmentSinkNoopVectorStore:
    """Vector store shim for attachment upload sink-only pipeline (skipped by SinkOrchestrator)."""

    async def apply(self, ctx: TransformContext) -> bool:
        return True


async def _purge_stored_attachments(
    blob_storage: BlobStorage, org_id: str, stored: list[tuple[str, str]],
) -> None:
    """A failed upload's stored file and parsed-block documents. Each upload has its own new virtual record, so
    no other record reads them. Best-effort: a failure here must not replace the error that triggered it."""
    for document_id, virtual_record_id in stored:
        try:
            if document_id:
                await blob_storage.purge_document(org_id, document_id)
            await blob_storage.purge_virtual_record_documents(org_id, virtual_record_id)
        except Exception:
            logger.warning("attachments.upload_purge_failed", exc_info=True)


async def _drop_virtual_record_mappings(graph_provider: IGraphDBProvider, stored: list[tuple[str, str]]) -> None:
    """A failed upload's mapping nodes, which its sink wrote next to the parsed blocks. Each is the upload's own new
    virtual record. After the purge, so a failed purge leaves the node; best-effort like the purge."""
    virtual_record_ids = list(dict.fromkeys(vrid for _, vrid in stored if vrid))
    if not virtual_record_ids:
        return
    try:
        await graph_provider.delete_nodes_and_edges(
            virtual_record_ids, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value,
        )
    except Exception:
        logger.warning("attachments.upload_mapping_drop_failed", exc_info=True)


async def _rollback_attachment_records(
    graph_provider: IGraphDBProvider,
    record_ids: list[str],
) -> None:
    """Undo the graph half of an attachment upload that failed partway through.

    Mirrors `delete_chat_attachment`: dropping the RECORDS node takes its
    IS_OF_TYPE and PERMISSION edges with it, and the FILES node shares the key.
    The stored bytes are purged by the caller (`_purge_stored_attachments`).

    Each collection is attempted independently so a failure on one still cleans
    the other. Both go through `delete_nodes_and_edges` rather than the cheaper
    `delete_nodes` the delete route uses for FILES: that route only reaches FILES
    once RECORDS cleanup has already taken the isOfType edge, whereas here FILES
    can be deleted while the edge is still live, and on Arango `delete_nodes`
    leaves edges behind (on Neo4j both are the same DETACH DELETE).

    Best-effort: a failure here must not replace the error that triggered it.
    """
    if not record_ids:
        return
    for collection in (CollectionNames.RECORDS.value, CollectionNames.FILES.value):
        try:
            await graph_provider.delete_nodes_and_edges(record_ids, collection)
        except Exception:
            logger.exception(
                "Failed to roll back partially uploaded attachments from %s; "
                "records may be orphaned: %s",
                collection,
                record_ids,
            )


# How long an undone upload waits for a store write that outlasted its cancel. A write still running then is
# cancelled and the upload undone anyway: the bound keeps a stalled store from holding a task for ever.
_LATE_WRITE_UNDO_BOUND_S = 120.0

# How long the late undo waits for the writes it cancelled at its bound to end: a file save that finished at the bound
# is still named by its cancelled naming step (a marker write), which the purge must come after.
_CANCELLED_WRITE_END_S = 10.0

# Holds each late undo until it ends: the event loop keeps only a weak reference to a task.
_late_undos: set[asyncio.Task[None]] = set()


def _undo_after_late_writes(
    writes: list[asyncio.Task[Any]],
    graph_provider: IGraphDBProvider,
    record_ids: list[str],
    blob_storage: BlobStorage,
    org_id: str,
    stored: list[tuple[str, str]],
) -> None:
    """Undo a cancelled upload once more, off the request, after the store writes its first undo could not wait for.

    Such a write is still in the store's hands, so what it lands comes after the rollback and purge already run;
    nothing else names these records or documents again. It outlives the request yet keeps its context: the deletes
    are scoped to the request's org. A write cancelled at the bound may still commit after this undo, and the process
    may end first: the upload's marker stays, and the janitor's ``chatCancelledUploads`` sweeps it until it settles.
    """
    undo = spawn_in_request(
        _undo_once_settled(writes, graph_provider, record_ids, blob_storage, org_id, stored),
        name="chat-attachment-late-undo",
    )
    _late_undos.add(undo)
    undo.add_done_callback(_late_undos.discard)


async def _undo_once_settled(
    writes: list[asyncio.Task[Any]],
    graph_provider: IGraphDBProvider,
    record_ids: list[str],
    blob_storage: BlobStorage,
    org_id: str,
    stored: list[tuple[str, str]],
) -> None:
    _, pending = await asyncio.wait(writes, timeout=_LATE_WRITE_UNDO_BOUND_S)
    for write in pending:
        write.cancel()
    if pending:
        await asyncio.wait(pending, timeout=_CANCELLED_WRITE_END_S)
    await _rollback_attachment_records(graph_provider, record_ids)
    await _purge_stored_attachments(blob_storage, org_id, stored)
    await _drop_virtual_record_mappings(graph_provider, stored)
    logger.log(
        logging.WARNING if pending else logging.INFO,
        "chat_attachment.late_undo",
        extra={"writes": len(writes), "outlasted_bound": len(pending), "bound_s": _LATE_WRITE_UNDO_BOUND_S},
    )


# Node's conversation routes (conversation:chat) and agent conversation routes
# (agent:execute) both forward here with the caller's token.
@router.post(
    "/chat/attachments/upload",
    dependencies=[
        Depends(
            require_scopes(
                OAuthScopes.CONVERSATION_CHAT,
                OAuthScopes.AGENT_EXECUTE,
                service_scopes=(TokenScopes.CONVERSATION_CREATE,),
            )
        )
    ],
)
async def upload_chat_attachments(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(get_config_service),
) -> dict[str, Any]:
    payload = await _parse_body(
        request, AttachmentUploadRequest, "Invalid attachment upload payload",
        max_bytes=_CHAT_ATTACHMENT_MAX_BODY_BYTES,
    )
    # A person is waiting: every parse below, however deep in a parser, runs on
    # the chat attachment pool, never behind background indexing.
    with interactive_parsing():
        try:
            return await _until_disconnected(
                request, _upload_chat_attachments(request, payload, graph_provider, config_service),
            )
        except HTTPException as exc:
            # Its detail names the person's file: the answer may, the request's log line (http.request.end) may not.
            mark_error(exc, hide_text=True)
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=action_failed("attach these files")) from e


async def _settled(task: asyncio.Task[Any], within: float | None = None) -> bool:
    """Return once *task* is done, however many times the caller is cancelled meanwhile, without ever cancelling it.

    For cleanup that needs a write's outcome: awaiting the task itself would pass a second cancel (a shutdown after
    a disconnect) on to the write. The caller is already handling a cancel and re-raises it afterwards. With
    *within*, False once that many seconds pass first; the task is left running.
    """
    loop = asyncio.get_running_loop()
    deadline = None if within is None else loop.time() + within
    while not task.done():
        remaining = None if deadline is None else deadline - loop.time()
        if remaining is not None and remaining <= 0:
            return False
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({task}, timeout=remaining)
    return True


# How long a cancelled upload waits for the file save it interrupted, as the sink's store writes do: a shutdown's
# cancel comes with about 10 s of the process monitor's stop wait left, and the storage session has no total timeout,
# so a peer that stops reading the body would otherwise hold the cancel, and the shutdown, for ever.
_SAVE_CANCEL_WAIT_S = 10.0


async def _name_late_save(
    saving: asyncio.Task[Any], marker: UploadMarker, record_id: str, virtual_record_id: str,
    stored: list[tuple[str, str]],
) -> None:
    """Wait for a save the cancelled upload stopped waiting for, then name its document to the late undo and the
    marker: storage chooses the id, so nothing else could erase the file it lands."""
    try:
        saved_id, _ = await saving
    except asyncio.CancelledError:
        # The late undo gave up at its bound: a save that finished before this step resumed has landed all the same,
        # and the purge the undo runs next erases only what is named here.
        if saving.done() and not saving.cancelled() and saving.exception() is None:
            saved_id, _ = saving.result()
            await _name_saved(marker, record_id, virtual_record_id, saved_id, stored)
        raise
    except Exception:
        return
    await _name_saved(marker, record_id, virtual_record_id, saved_id, stored)


async def _name_saved(
    marker: UploadMarker, record_id: str, virtual_record_id: str, saved_id: str | None,
    stored: list[tuple[str, str]],
) -> None:
    stored.append((saved_id or "", virtual_record_id))
    if saved_id:
        with contextlib.suppress(UploadMarkerError):
            await marker.stored(record_id, saved_id)


# How often an upload checks that its caller is still there.
_DISCONNECT_POLL_S = 0.5


async def _until_disconnected(request: Request, work: Any) -> Any:  # noqa: ANN401 - the coroutine's own result
    """Await *work*, cancelling it when the caller goes away (a removed chip, a closed tab, Node's abort).

    The cancellation reaches whatever the upload is doing: a parse worker is killed, a LibreOffice run is stopped,
    vision calls end, and the upload's own cleanup removes what it stored. Starts only once the body is read: until
    then a check for a disconnect would take a chunk of the body.
    """
    task = spawn_in_request(work, name="chat-attachment-upload")
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=_DISCONNECT_POLL_S)
            if done:
                return task.result()
            try:
                gone = await request.is_disconnected()
            except Exception:
                logger.debug("chat_attachment.upload cannot watch for a disconnect", exc_info=True)
                # Shielded: a cancel of the route reaches the upload once, from the finally below.
                return await asyncio.shield(task)
            if gone is True:
                logger.info("chat_attachment.upload", extra={"outcome": "client_disconnected"})
                route = asyncio.current_task()
                cancels_before = route.cancelling() if route is not None else 0
                task.cancel()
                await _settled(task)
                # The upload's rollback ran to its end; a cancel of the route meanwhile (a shutdown) goes on now.
                if route is not None and route.cancelling() > cancels_before:
                    raise asyncio.CancelledError
                with contextlib.suppress(asyncio.CancelledError):
                    task.result()
                return JSONResponse(status_code=499, content={"detail": "The upload was cancelled."})
    finally:
        if not task.done():
            task.cancel()
            # Awaiting the task would pass a second cancel of the route into the upload's rollback.
            await _settled(task)
            if not task.cancelled():
                task.exception()


async def _begin_upload_marker(
    config_service: ConfigurationService, org_id: str, planned: list[tuple[str, str]],
) -> UploadMarker:
    """The upload's write-ahead marker, or a refusal: no store write may happen that nothing could later erase."""
    try:
        return await begin_upload(config_service, org_id, planned, get_epoch_timestamp_in_ms())
    except UploadMarkerError as e:
        raise HTTPException(status_code=503, detail=action_failed("upload these files")) from e


async def _name_stored_document(marker: UploadMarker, record_id: str, document_id: str) -> None:
    try:
        await marker.stored(record_id, document_id)
    except UploadMarkerError as e:
        raise HTTPException(status_code=503, detail=action_failed("upload these files")) from e


async def _upload_chat_attachments(
    request: Request,
    payload: AttachmentUploadRequest,
    graph_provider: IGraphDBProvider,
    config_service: ConfigurationService,
) -> dict[str, Any]:

    user = request.state.user or {}
    org_id = user.get("orgId")
    user_id = user.get("userId")

    if not org_id:
        raise HTTPException(status_code=400, detail="Missing org context for attachment upload")
    if not user_id:
        raise HTTPException(status_code=400, detail="Missing user context for attachment upload")
    uploader = Uploader.from_claims(user)
    is_service_account = uploader.kind is UploaderKind.SERVICE_ACCOUNT

    if not payload.attachments:
        raise HTTPException(status_code=400, detail="No attachments provided")
    if len(payload.attachments) > CHAT_ATTACHMENT_MAX_FILES:
        raise HTTPException(
            status_code=400,
            detail=f"A message can have at most {CHAT_ATTACHMENT_MAX_FILES} attachments. Attach fewer files.",
        )

    # Resolve the auth `userId` to the User node's internal key so that
    # permission edges MATCH the User node (graph providers key User nodes
    # by `_key`/`id`, not by the auth `userId`). Service-account callers
    # have no User node and skip permission edges, so the lookup is skipped.
    user_key: str | None = None
    if not is_service_account:
        # The person's record in this org (a person in two orgs has one in each): the attachment's owner edge starts there.
        user_doc = await get_user_or_503(graph_provider, user_id, org_id=org_id)
        if not user_doc:
            raise HTTPException(status_code=404, detail="User not found for attachment upload")
        user_key = user_doc.get("_key") or user_doc.get("id")
        if not user_key:
            logger.error("chat_attachment.user_malformed user_id=%s", user_id)
            raise HTTPException(status_code=500, detail=action_failed("upload these files"))

    now = get_epoch_timestamp_in_ms()
    tracked = await uploads_tracked(config_service)
    upload_limit = parse_upload_limit(await config_service.get_config(PLATFORM_SETTINGS_KEY, default={}))
    uploaded_refs: list[dict[str, Any]] = []
    record_docs: list[dict[str, Any]] = []
    file_docs: list[dict[str, Any]] = []
    parsed_blocks_by_record: dict[str, BlocksContainer] = {}
    ocr_image_pages_used = 0
    request_bytes = 0
    loop = asyncio.get_running_loop()
    upload_deadline = loop.time() + _CHAT_ATTACHMENT_UPLOAD_BUDGET_S

    container: QueryAppContainer = request.app.container
    service_logger = container.logger()
    graphdb = GraphDBTransformer(graph_provider=graph_provider, logger=service_logger)
    blob_storage = BlobStorage(logger=service_logger, config_service=config_service, graph_provider=graph_provider)
    pdf_processor = PDFPlumberOpenCVProcessor(logger=logger, config=config_service)

    # Bytes are stored before the request can fail (an unreadable file, a graph write): a failed upload purges
    # what it stored, or nothing would ever name those documents again (CLEANUP-G5).
    stored: list[tuple[str, str]] = []
    late_writes: list[asyncio.Task[Any]] = []
    # Chosen up front so the marker written before the first store write already names every id the upload writes.
    planned = [(new_time_ordered_id(), new_time_ordered_id()) for _ in payload.attachments]
    marker: UploadMarker | None = None
    try:
        for item, (record_id, virtual_record_id) in zip(payload.attachments, planned, strict=True):
            if not _is_supported_attachment_mime(item.mimeType):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"{item.fileName} can't be attached because that file type isn't supported. "
                        "You can attach PDF, Word (DOCX), Excel (XLSX), PowerPoint (PPTX, PPT), CSV, TSV, text, "
                        "Markdown, JPEG and PNG files."
                    ),
                )
            if item.size <= 0:
                raise HTTPException(status_code=400, detail=f"{item.fileName} is empty. Attach a file that has content.")
            max_bytes = _attachment_max_bytes(item.mimeType)
            # Checked on the base64 first, so an oversized file is never decoded.
            if len(item.contentBase64) > (max_bytes * 4) // 3 + 4:
                raise HTTPException(status_code=413, detail=_attachment_too_large(item.fileName, max_bytes))

            extension = _attachment_extension(item.fileName, item.mimeType)
            is_image = _is_image_attachment(item.mimeType)
            is_text = _is_text_attachment(item.mimeType)
            is_docx = _is_docx_attachment(item.mimeType)
            is_spreadsheet = _is_spreadsheet_attachment(item.mimeType)
            is_delimited = _is_delimited_attachment(item.mimeType)
            is_presentation = _is_presentation_attachment(item.mimeType)

            try:
                file_binary = base64.b64decode(item.contentBase64, validate=True)
            except Exception:
                raise HTTPException(status_code=400, detail=_attachment_unreadable(item.fileName, "upload"))
            if not file_binary:
                raise HTTPException(status_code=400, detail=f"{item.fileName} is empty. Attach a file that has content.")
            if len(file_binary) > max_bytes:
                raise HTTPException(status_code=413, detail=_attachment_too_large(item.fileName, max_bytes))
            if len(file_binary) > upload_limit:
                raise HTTPException(status_code=413, detail=_attachment_over_upload_limit(item.fileName, upload_limit))
            request_bytes += len(file_binary)
            if request_bytes > CHAT_ATTACHMENT_MAX_REQUEST_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="These attachments are too large to upload together. Attach fewer or smaller files.",
                )
            # Before the bytes are stored: a file that will never be read costs no write and no purge.
            if is_presentation:
                try:
                    presentations.preflight(file_binary, item.fileName, record_id=record_id)
                except presentations.PresentationAttachmentError as e:
                    raise HTTPException(status_code=e.status, detail=e.message) from e
            elif is_docx:
                try:
                    documents.preflight(file_binary, item.fileName, record_id=record_id)
                except documents.DocumentAttachmentError as e:
                    raise HTTPException(status_code=e.status, detail=e.message) from e

            if marker is None:
                marker = await _begin_upload_marker(config_service, org_id, planned)
            saving = spawn_in_request(blob_storage.save_binary_to_storage(
                org_id=org_id,
                record_id=record_id,
                file_name=item.fileName,
                extension=extension,
                content_type=item.mimeType,
                binary_data=file_binary,
            ), name="chat-attachment-save")
            try:
                storage_doc_id, _ = await asyncio.shield(saving)
            except asyncio.CancelledError:
                # Cancelled mid-write (the caller left): wait for the write so the purge below can name it.
                if not await _settled(saving, within=_SAVE_CANCEL_WAIT_S):
                    late_writes.append(spawn_in_request(
                        _name_late_save(saving, marker, record_id, virtual_record_id, stored),
                        name="chat-attachment-late-save",
                    ))
                    raise
                with contextlib.suppress(Exception):
                    saved_id, _ = saving.result()
                    stored.append((saved_id or "", virtual_record_id))
                    if saved_id:
                        # The purge below may fail: the marker must name what it is to erase.
                        await marker.stored(record_id, saved_id)
                raise
            stored.append((storage_doc_id or "", virtual_record_id))
            if storage_doc_id:
                await _name_stored_document(marker, record_id, storage_doc_id)
            external_record_id = storage_doc_id if storage_doc_id else record_id

            record_doc, file_doc = attachment_documents(
                org_id,
                AttachmentFile(
                    record_id=record_id,
                    virtual_record_id=virtual_record_id,
                    file_name=item.fileName,
                    extension=extension,
                    mime_type=item.mimeType,
                    size=len(file_binary),
                    external_record_id=external_record_id,
                ),
                uploader,
                now,
                tracked=tracked,
                conversation_id=payload.conversationId,
            )

            needs_ocr = False
            parse_mode = "pdfplumber"
            if is_image:
                try:
                    block_containers = await asyncio.to_thread(_build_image_blocks, file_binary, item.mimeType)
                    parsed_blocks_by_record[record_id] = block_containers
                    parse_mode = "image_direct"
                except Exception as e:
                    logger.warning("Chat attachment %s could not be read: %s", item.fileName, error_text(e))
                    raise HTTPException(status_code=400, detail=_attachment_unreadable(item.fileName, "image"))
            elif is_text:
                try:
                    block_containers = await _build_text_blocks(file_binary)
                    parsed_blocks_by_record[record_id] = block_containers
                    parse_mode = "text"
                except Exception as e:
                    logger.warning("Chat attachment %s could not be read: %s", item.fileName, error_text(e))
                    raise HTTPException(status_code=400, detail=_attachment_unreadable(item.fileName, "text"))
            elif is_docx:
                try:
                    block_containers = await documents.read_document(
                        file_binary, item.fileName, deadline=upload_deadline, record_id=record_id,
                    )
                except documents.DocumentAttachmentError as e:
                    raise HTTPException(status_code=e.status, detail=e.message) from e
                parsed_blocks_by_record[record_id] = block_containers
                parse_mode = "docling"
            elif is_spreadsheet:
                try:
                    block_containers = await _build_excel_blocks(
                        file_binary, item.fileName, config_service,
                        private=await _private_ai_mode(config_service, org_id),
                    )
                    parsed_blocks_by_record[record_id] = block_containers
                    parse_mode = "excel_lightweight"
                except (ParseWorkerError, TimeoutError, BrokenProcessPool, MemoryError) as e:
                    # Same as the PDF branch: a worker that overran or died is most likely out of
                    # memory, not a damaged file. ParseWorkerError is a ParseError, so it goes first.
                    logger.warning("Chat attachment %s could not be read in time: %r", item.fileName, e)
                    raise HTTPException(status_code=422, detail=_attachment_too_heavy(item.fileName)) from e
                except ParseError as e:
                    logger.warning("Chat attachment %s could not be read: %s", item.fileName, error_text(e))
                    if e.message == EXCEL_TOO_LARGE:
                        raise HTTPException(status_code=400, detail=EXCEL_TOO_LARGE) from e
                    raise HTTPException(
                        status_code=400, detail=_attachment_unreadable(item.fileName, "spreadsheet"),
                    ) from e
                except Exception as e:
                    logger.warning("Chat attachment %s could not be read: %s", item.fileName, error_text(e))
                    raise HTTPException(status_code=400, detail=_attachment_unreadable(item.fileName, "spreadsheet"))
            elif is_presentation:
                try:
                    block_containers = await presentations.read_presentation(
                        file_binary, item.fileName, deadline=upload_deadline, record_id=record_id,
                    )
                except presentations.PresentationAttachmentError as e:
                    raise HTTPException(status_code=e.status, detail=e.message) from e
                parsed_blocks_by_record[record_id] = block_containers
                parse_mode = "presentation"
            elif is_delimited:
                try:
                    block_containers = await _build_csv_blocks(
                        file_binary, item.fileName, config_service, item.mimeType,
                        private=await _private_ai_mode(config_service, org_id),
                    )
                    parsed_blocks_by_record[record_id] = block_containers
                    parse_mode = "csv_lightweight"
                except Exception as e:
                    logger.warning("Chat attachment %s could not be read: %s", item.fileName, error_text(e))
                    raise HTTPException(status_code=400, detail=_attachment_unreadable(item.fileName, "csv"))
            else:
                try:
                    # pdfplumber and the layout parser are pure Python and hold the GIL,
                    # so they run in parse workers: a slow or hostile file then costs
                    # its own upload only, never this loop or this process's memory.
                    async with asyncio.timeout_at(upload_deadline):
                        needs_ocr, page_count = await parse_pool.submit(
                            needs_ocr_and_page_count,
                            file_binary,
                            CHAT_PDF_PAGE_CAP,
                            label=item.fileName,
                            size=len(file_binary),
                            kind=ParseKind.INSPECT,
                        )
                        if page_count > CHAT_PDF_PAGE_CAP:
                            raise HTTPException(status_code=400, detail=_attachment_too_long(item.fileName, page_count))
                        if needs_ocr:
                            if ocr_image_pages_used + page_count > OCR_IMAGE_PAGE_CAP:
                                raise HTTPException(
                                    status_code=400,
                                    detail=(
                                        f"{item.fileName} has too many scanned pages to attach: the limit is "
                                        f"{OCR_IMAGE_PAGE_CAP} scanned pages per message. Attach fewer pages "
                                        "or split the document."
                                    ),
                                )
                            png_pages = await parse_pool.submit(
                                render_all_pages_as_png,
                                file_binary,
                                144,
                                label=item.fileName,
                                size=len(file_binary),
                                kind=ParseKind.RENDER,
                            )
                            block_containers = _build_pdf_image_blocks(png_pages)
                            ocr_image_pages_used += page_count
                            parse_mode = "image_direct"
                        else:
                            parsed_data = await pdf_processor.parse_document(item.fileName, file_binary)
                            block_containers = await pdf_processor.create_blocks(parsed_data, skip_llm_enrichment=True)
                            parse_mode = "pdfplumber"
                    parsed_blocks_by_record[record_id] = block_containers
                except HTTPException:
                    raise
                except TimeoutError as e:
                    # The upload deadline fired: the file was being read, just not fast enough.
                    logger.warning("Chat attachment %s could not be read in time: %r", item.fileName, e)
                    raise HTTPException(status_code=422, detail=_attachment_too_slow(item.fileName)) from e
                except (ParseWorkerError, BrokenProcessPool, MemoryError) as e:
                    # A worker that died, or a renderer it started that
                    # died: most likely out of memory, not a damaged file.
                    logger.warning("Chat attachment %s could not be read in time: %r", item.fileName, e)
                    raise HTTPException(status_code=422, detail=_attachment_too_heavy(item.fileName)) from e
                except Exception as e:
                    logger.warning("Chat attachment %s could not be read: %s", item.fileName, error_text(e))
                    raise HTTPException(status_code=400, detail=_attachment_unreadable(item.fileName, "pdf"))
            record_doc["isVLMOcrProcessed"] = needs_ocr
            record_docs.append(record_doc)
            file_docs.append(file_doc)
            uploaded_refs.append(
                {
                    "recordId": record_id,
                    "recordName": item.fileName,
                    "mimeType": item.mimeType,
                    "extension": extension,
                    "virtualRecordId": record_doc.get("virtualRecordId", virtual_record_id),
                    "parseMode": parse_mode,
                    # Deprecated: kept for backward compatibility with clients still
                    # reading `ocrMode`. `parse_mode` covers non-OCR parse paths too
                    # (e.g. csv_lightweight, docling) so `parseMode` is the canonical field.
                    "ocrMode": parse_mode,
                }
            )

        # Records, files, edges and the sink's blob write are five separate round
        # trips with no shared transaction, so a failure partway leaves a record the
        # user can neither see nor delete. Undo the graph writes before surfacing it.
        try:
            writing = spawn_in_request(write_attachment_graph(
                graph_provider, org_id, record_docs, file_docs, uploader, user_key, get_epoch_timestamp_in_ms()
            ), name="chat-attachment-graph-write")
            try:
                await asyncio.shield(writing)
            except asyncio.CancelledError:
                # A statement the store already received commits whether or not anyone waits: the undo below must
                # follow it, or it deletes nothing and the write lands afterwards.
                await _settled(writing)
                raise

            sink_orchestrator = SinkOrchestrator(
                graphdb=graphdb,
                blob_storage=blob_storage,
                vector_store=_AttachmentSinkNoopVectorStore(),
                graph_provider=graph_provider,
                logger=service_logger,
                config_service=config_service,
            )

            # One budget for the whole request: its records are indexed one after
            # another, and the Slack bot and API send up to 10 files in one upload.
            describe_deadline = min(
                loop.time() + _CHAT_ATTACHMENT_IMAGE_DESCRIPTION_BUDGET_S, upload_deadline
            )
            with collecting_late_writes() as late_writes:
                for record_doc in record_docs:
                    record_id = record_doc.get("_key") or record_doc.get("id")
                    block_containers = parsed_blocks_by_record.get(record_id)
                    if block_containers is None:
                        continue

                    record = convert_record_dict_to_record(record_doc)
                    record.block_containers = block_containers
                    record.virtual_record_id = record_doc.get("virtualRecordId")
                    ctx = TransformContext(
                        record=record,
                        settings={
                            "sink_only": True,
                            "skip_vector_store": True,
                            IMAGE_DESCRIPTION_BUDGET_S: max(describe_deadline - loop.time(), 0.0),
                        },
                    )
                    await sink_orchestrator.index(ctx)
        except BaseException:
            # A cancelled upload (its caller went away) is undone too: nobody will ever name these records.
            await _rollback_attachment_records(
                graph_provider, [rd["_key"] for rd in record_docs]
            )
            raise

    except BaseException:
        await _purge_stored_attachments(blob_storage, org_id, stored)
        await _drop_virtual_record_mappings(graph_provider, stored)
        if late_writes:
            _undo_after_late_writes(
                # The list itself, not a copy: a late save names its document in it once it lands.
                late_writes, graph_provider, [rd["_key"] for rd in record_docs], blob_storage, org_id, stored,
            )
        # The marker stays: the janitor sweeps it until no write this upload began is left to land.
        raise

    if marker is not None:
        await marker.finish()
    return {
        "conversationId": payload.conversationId,
        "attachments": uploaded_refs,
    }


class AttachmentPermissionRequest(BaseModel):
    userIds: list[str]
    recordIds: list[str]
    # Revoke only: also every other user holding a READER grant on the records (a deleted chat's viewers).
    allReaders: bool = False


class ArtifactPermissionRequest(BaseModel):
    conversationId: str
    userIds: list[str]
    allReaders: bool = False


async def _with_all_readers(
    graph_provider: IGraphDBProvider, user_ids: list[str], record_ids: list[str],
) -> list[str]:
    """``user_ids`` and every user with a permission edge on the records. The revoke keeps OWNER and direct-share
    edges, so only the grants a conversation gave are taken. A failed read raises: nobody is left out silently."""
    found = list(user_ids)
    for record_id in dict.fromkeys(record_ids):
        users = await graph_provider.get_users_with_permission_to_node(
            record_id, CollectionNames.RECORDS.value, raise_on_error=True,
        )
        found.extend(u.user_id for u in users if u.user_id)
    return list(dict.fromkeys(found))


_PERMISSION_EDGE_LOOKUP_CONCURRENCY = 16


def _permission_grantor(claims: Mapping[str, Any]) -> tuple[str, str]:
    """Node signs the conversation owner's `userId`/`orgId` into the service token
    only after checking ownership or sharing in Mongo; the body is never trusted
    for either."""
    org_id = claims.get("orgId")
    grantor_user_id = claims.get("userId")
    if not org_id or not grantor_user_id:
        raise HTTPException(status_code=400, detail="Service token must carry orgId and userId")
    return org_id, grantor_user_id


async def _resolve_user_keys(
    graph_provider: IGraphDBProvider, org_id: str, user_ids: list[str]
) -> list[str]:
    """Resolve auth `userId`s to the User node's internal `_key`/`id` — permission
    edges MATCH the User node, not the auth `userId`. Unresolvable users are logged
    and skipped rather than failing the whole batch."""
    user_keys: list[str] = []
    for user_id in user_ids:
        user_doc = await _user_doc(graph_provider, user_id, org_id)
        if not user_doc:
            logger.warning("User not found for permission grant/revoke, skipping: %s", user_id)
            continue
        user_key = user_doc.get("_key") or user_doc.get("id")
        if not user_key:
            logger.warning("Resolved user missing _key/id, skipping: %s", user_id)
            continue
        user_keys.append(user_key)
    return user_keys


async def _user_doc(graph_provider: IGraphDBProvider, user_id: str, org_id: str) -> dict[str, Any] | None:
    """Another user's graph record in ``org_id`` (not the caller's, so no ensurer). An outage is a 503, not "not found":
    a revoke that skipped the user would answer 0 and leave their READER edges."""
    return await await_or_503(graph_provider.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id))


async def _permission_edge(
    graph_provider: IGraphDBProvider, user_key: str, record_id: str
) -> dict[str, Any] | None:
    """The `USER -> RECORD` permission edge, or None. An outage is a 503, not "no edge"."""
    return await await_or_503(
        graph_provider.get_edge(
            from_id=user_key,
            from_collection=CollectionNames.USERS.value,
            to_id=record_id,
            to_collection=CollectionNames.RECORDS.value,
            collection=CollectionNames.PERMISSION.value,
            raise_on_error=True,
        )
    )


async def _get_permission_edges(
    graph_provider: IGraphDBProvider, pairs: list[tuple[str, str]]
) -> list[dict[str, Any] | None]:
    """`USER -> RECORD` permission edge (or None) for each `(user_key, record_id)`, in order."""
    return await gather_with_concurrency(
        _PERMISSION_EDGE_LOOKUP_CONCURRENCY,
        *(_permission_edge(graph_provider, user_key, record_id) for user_key, record_id in pairs),
    )


async def _records_owned_by(
    graph_provider: IGraphDBProvider, org_id: str, grantor_user_id: str, record_ids: list[str]
) -> set[str]:
    """Only records the grantor OWNS may be shared onward. Attachment recordIds come
    from the client's message body, so without this a sharer could hand out (or
    strip) access to records they cannot see themselves."""
    grantor_keys = await _resolve_user_keys(graph_provider, org_id, [grantor_user_id])
    if not grantor_keys or not record_ids:
        return set()
    edges = await _get_permission_edges(
        graph_provider, [(grantor_keys[0], record_id) for record_id in record_ids]
    )
    return {
        record_id
        for record_id, edge in zip(record_ids, edges)
        if edge and edge.get("role") == "OWNER"
    }


async def _records_of_a_removed(
    graph_provider: IGraphDBProvider, org_id: str, user_id: str, record_ids: list[str]
) -> list[dict[str, Any]]:
    """Of the org's records, those that name as uploader a person whose account is gone, and the OWNER edge with it; none
    while the account is there."""
    if not record_ids or await _resolve_user_keys(graph_provider, org_id, [user_id]):
        return []
    rows = await await_or_503(graph_provider.get_nodes_by_field_in(
        CollectionNames.RECORDS.value, "id", record_ids, raise_on_error=True,
    ))
    return [
        {**row, "id": str(row.get("id") or row.get("_key"))}
        for row in rows if org_of(row) == org_id and recorded_uploader(row) == user_id
    ]


async def _records_theirs_to_give(
    graph_provider: IGraphDBProvider, org_id: str, grantor_user_id: str, record_ids: list[str]
) -> set[str]:
    """The records whose chat grants are the grantor's to give and take: those they own, or, once their account is
    gone, those that name them."""
    return await _records_owned_by(graph_provider, org_id, grantor_user_id, record_ids) or {
        row["id"] for row in await _records_of_a_removed(graph_provider, org_id, grantor_user_id, record_ids)
    }


async def _user_record_pairs(
    graph_provider: IGraphDBProvider, org_id: str, user_ids: list[str], record_ids: list[str]
) -> tuple[list[tuple[str, str]], list[dict[str, Any] | None]]:
    user_keys = await _org_user_keys(graph_provider, org_id, user_ids)
    pairs = [
        (user_key, record_id)
        for user_key in dict.fromkeys(user_keys)
        for record_id in dict.fromkeys(record_ids)
    ]
    return pairs, await _get_permission_edges(graph_provider, pairs)


async def _grant_reader_permissions(
    graph_provider: IGraphDBProvider,
    org_id: str,
    grantor_user_id: str,
    user_ids: list[str],
    record_ids: list[str],
) -> int:
    """Create READER edges for pairs with no permission edge yet, on records the
    grantor owns. Other edges are left alone: `batch_create_edges` overwrites
    every property, so re-granting would downgrade an OWNER edge and rewrite edges
    on every shared conversation view. The exception is an artifact the owner also
    shared directly: its edge records the conversation grant once, so taking the
    direct share away later leaves the chat's access."""
    if not user_ids or not record_ids:
        return 0

    pairs, existing = await _user_record_pairs(graph_provider, org_id, user_ids, record_ids)
    missing = [pair for pair, edge in zip(pairs, existing) if edge is None]
    direct_only = [
        (pair, edge)
        for pair, edge in zip(pairs, existing)
        if is_direct_share(edge) and not edge.get("chatGranted")
    ]
    if not missing and not direct_only:
        return 0

    wanted = list(dict.fromkeys([rid for _, rid in missing] + [rid for (_, rid), _ in direct_only]))
    owned = await _records_theirs_to_give(graph_provider, org_id, grantor_user_id, wanted)
    ts = get_epoch_timestamp_in_ms()
    edges: list[dict[str, Any]] = [
        {
            "from_id": user_key,
            "from_collection": CollectionNames.USERS.value,
            "to_id": record_id,
            "to_collection": CollectionNames.RECORDS.value,
            "type": "USER",
            "role": "READER",
            "createdAtTimestamp": ts,
            "updatedAtTimestamp": ts,
        }
        for user_key, record_id in missing
        if record_id in owned
    ]
    edges += [
        reader_edge(
            user_key, record_id, direct=True, chat=True, now=ts, created_at=edge.get("createdAtTimestamp"),
            shared_version=edge.get(SHARED_VERSION),
        )
        for (user_key, record_id), edge in direct_only
        if record_id in owned
    ]
    if edges:
        await graph_provider.batch_create_edges(edges, CollectionNames.PERMISSION.value)
        await notify_principals_changed(org_id, user_ids=user_ids)  # a new READER grant
    return len(edges)


async def _revoke_reader_permissions(
    graph_provider: IGraphDBProvider,
    org_id: str,
    grantor_user_id: str,
    user_ids: list[str],
    record_ids: list[str],
) -> int:
    """Remove READER edges on records the grantor owns. `batch_delete_edges` matches
    `(_from, _to)` regardless of role, so without the READER filter an unshare that
    names the owner would delete the owner's own OWNER edges. An artifact the
    owner also shared directly keeps its edge and only loses the chat's grant."""
    if not user_ids or not record_ids:
        return 0

    pairs, existing = await _user_record_pairs(graph_provider, org_id, user_ids, record_ids)
    readers = [
        pair
        for pair, edge in zip(pairs, existing)
        if edge and edge.get("role") == "READER" and not is_direct_share(edge)
    ]
    also_direct = [
        (pair, edge)
        for pair, edge in zip(pairs, existing)
        if is_direct_share(edge) and edge.get("chatGranted")
    ]
    if not readers and not also_direct:
        return 0

    owned = await _records_theirs_to_give(
        graph_provider,
        org_id,
        grantor_user_id,
        list(dict.fromkeys([rid for _, rid in readers] + [rid for (_, rid), _ in also_direct])),
    )
    ts = get_epoch_timestamp_in_ms()
    direct_kept = [
        reader_edge(
            user_key, record_id, direct=True, chat=False, now=ts, created_at=edge.get("createdAtTimestamp"),
            shared_version=edge.get(SHARED_VERSION),
        )
        for (user_key, record_id), edge in also_direct
        if record_id in owned
    ]
    if direct_kept:
        await graph_provider.batch_create_edges(direct_kept, CollectionNames.PERMISSION.value)
    edges: list[dict[str, Any]] = [
        {
            "from_id": user_key,
            "from_collection": CollectionNames.USERS.value,
            "to_id": record_id,
            "to_collection": CollectionNames.RECORDS.value,
        }
        for user_key, record_id in readers
        if record_id in owned
    ]
    if edges:
        await graph_provider.batch_delete_edges(edges, CollectionNames.PERMISSION.value)
    if edges or direct_kept:
        await notify_principals_changed(org_id, user_ids=user_ids)  # a narrowing PERMISSION write
    return len(edges) + len(direct_kept)


async def _get_artifact_record_ids_for_conversation(
    graph_provider: IGraphDBProvider, org_id: str, conversation_id: str
) -> list[str]:
    """Every artifact record id (`_key`, shared with its `records` doc) in a
    conversation. Sorted so SKIP/LIMIT pages don't overlap or skip, and raises on
    graph errors (an outage as a 503) rather than reporting them as "no artifacts"."""
    record_ids: list[str] = []
    skip = 0
    page_size = 200
    while True:
        docs = await await_or_503(
            graph_provider.get_documents_paginated(
                CollectionNames.ARTIFACTS.value,
                skip=skip,
                limit=page_size,
                filters={"orgId": org_id, "conversationId": conversation_id},
                sort_field="_key",
                raise_on_error=True,
            )
        )
        if not docs:
            break
        for doc in docs:
            record_id = doc.get("_key") or doc.get("id")
            if record_id:
                record_ids.append(record_id)
        if len(docs) < page_size:
            break
        skip += page_size
    return record_ids


async def _attachment_caller(
    request: Request, graph_provider: IGraphDBProvider,
) -> tuple[str, str | None, bool]:
    """(org id, the caller's User node key, is a service account). A service
    account has no User node, so it owns no attachment."""
    user = request.state.user or {}
    org_id = user.get("orgId")
    if not org_id:
        raise HTTPException(status_code=400, detail="Missing org context")
    if user.get("isServiceAccount"):
        return org_id, None, True
    user_id = user.get("userId")
    user_doc = await get_caller_user(graph_provider, user_id, org_id=org_id) if user_id else None
    return org_id, (user_doc or {}).get("_key") or (user_doc or {}).get("id"), False


# The ids come from the client: bound the graph reads they cause.
_OWNERSHIP_CHECKS_AT_ONCE = 8


async def _owned_chat_attachments(
    graph_provider: IGraphDBProvider, org_id: str, user_key: str | None, record_ids: list[str],
) -> list[str]:
    """The ids that are chat attachments of this org uploaded by this user. The
    ids come from the client and a READER edge written here is honoured by every
    permission check, so only the uploader may share, unshare or delete one."""
    if not user_key:
        return []

    async def owned(record_id: str) -> bool:
        record = await get_document_or_503(graph_provider, record_id, CollectionNames.RECORDS.value)
        if not is_chat_attachment(record, org_id):
            return False
        edge = await _permission_edge(graph_provider, user_key, record_id)
        return (edge or {}).get("role") == "OWNER"

    ids = list(dict.fromkeys(r for r in record_ids if r))
    flags = await gather_with_concurrency(_OWNERSHIP_CHECKS_AT_ONCE, *(owned(r) for r in ids))
    return [r for r, ok in zip(ids, flags) if ok]


async def _grantor_chat_attachments(
    graph_provider: IGraphDBProvider, org_id: str, grantor_user_id: str, record_ids: list[str],
) -> list[str]:
    """The attachment routes take record ids from the client; only this org's chat
    attachments the grantor uploaded may be shared or unshared through them, never
    a collection file or connector record the grantor happens to own."""
    grantor_keys = await _resolve_user_keys(graph_provider, org_id, [grantor_user_id])
    if not grantor_keys:
        ids = list(dict.fromkeys(r for r in record_ids if r))
        theirs = await _records_of_a_removed(graph_provider, org_id, grantor_user_id, ids)
        return [row["id"] for row in theirs if is_chat_attachment(row, org_id)]
    return await _owned_chat_attachments(graph_provider, org_id, grantor_keys[0], record_ids)


async def _org_user_keys(
    graph_provider: IGraphDBProvider, org_id: str, user_ids: list[str],
) -> list[str]:
    """User node keys for the ids that are users of this org; others are skipped."""
    keys: list[str] = []
    for user_id in dict.fromkeys(user_ids):
        user_doc = await _user_doc(graph_provider, user_id, org_id)
        user_key = (user_doc or {}).get("_key") or (user_doc or {}).get("id")
        if not user_key or user_doc.get("orgId") != org_id:
            logger.warning("Not a user of this org, skipping: %s", user_id)
            continue
        keys.append(user_key)
    return keys


# Records read per address; an address that fills it is treated as unreadable.
_RECORDS_PER_URL_LIMIT = 50

# The access route answers within this, or says the check is unavailable. A statement limit stops
# work a slow graph is still doing; this also ends the wait on one that stopped answering at all
# (a paused server, a dead connection), so abandoned checks don't pile up behind the readers.
# Node's read waits a little longer than this (`DEFAULT_CHECK_TIMEOUT_MS`), so either answer reaches it.
RECORD_ACCESS_BUDGET_SECONDS = 5.0
# The longest provenance may add to an answer when the caller sets no answer time: well inside the caller's own
# read deadline, so display data never decides whether the answer arrives.
PROVENANCE_DEFAULT_SECONDS = 0.5

# One request carries every record id one read of a reader needs, up to this many: the reader and their grants are
# resolved once, and the ids are checked a chunk at a time, a few chunks at once.
RECORD_ACCESS_MAX_IDS = 10_000
_RECORD_ACCESS_CHUNK = 500
_RECORD_ACCESS_PARALLEL = 4

# How long a reader may rely on an answer of this route. A permission change that goes through the graph moves its
# epochs sooner; this bounds the rest (a change made where no epoch moves).
RECORD_ACCESS_VALID_MS = 30_000


class KnowledgeLimitBody(BaseModel):
    """What the token the reader's own request came with may reach (``KnowledgeLimit`` in the API): ids of whole apps
    and collections, record groups, and records."""

    apps: list[str] = Field(default_factory=list, max_length=50)
    recordGroups: list[str] = Field(default_factory=list, max_length=50)
    records: list[str] = Field(default_factory=list, max_length=50)


class ConnectionLimitBody(BaseModel):
    apps: list[str] = Field(default_factory=list, max_length=500)
    recordGroups: list[str] = Field(default_factory=list, max_length=500)
    records: list[str] = Field(default_factory=list, max_length=500)


class RecordAccessRequest(BaseModel):
    recordIds: list[str] = Field(default_factory=list, max_length=RECORD_ACCESS_MAX_IDS)
    # Addresses of records known only by link (a tool's reference data): readable
    # when every live record stored at the address is readable.
    webUrls: list[str] = Field(default_factory=list, max_length=500)
    # The reader's own request came with a token limited to these sources (a connected app or a personal access
    # token): what lies outside them is unreadable for this read, as for every other read by that token.
    knowledgeLimit: KnowledgeLimitBody | None = None
    # "provenance": source dates, folder trail, Author and Last modified by of the readable records, for this viewer.
    include: list[Literal["provenance"]] = Field(default_factory=list, max_length=1)
    # The limit of the connected app the viewer reads through (Node's authenticated request). It only narrows the
    # folder trails provenance shows; it never widens what is readable.
    connectionLimit: ConnectionLimitBody | None = None
    # With "provenance": answer within this many ms of receipt (the caller's deadline less a margin), without
    # provenance when that is all the time allows. Without it provenance gets PROVENANCE_DEFAULT_SECONDS at most.
    answerWithinMs: int | None = Field(default=None, ge=0, le=int(RECORD_ACCESS_BUDGET_SECONDS * 1000))
    # Answer for what this agent reads its knowledge as now (``_agent_reader_id``), not for the viewer: an answer a
    # service agent gave from its own access stays while the agent can still open what it read.
    agentKey: str | None = Field(default=None, min_length=1, max_length=200)
    # Count a placeholder folder the viewer may browse as readable: a source picker offers those too.
    includePlaceholders: bool = False


class InactiveReaderError(Exception):
    """The reader's account was removed or switched off: nothing is theirs to read."""


def _is_live_account(user: Mapping[str, Any]) -> bool:
    # Soft-delete clears `isActive`; switching an account off sets `isDisabled`. Absence reads as live: nodes
    # written before these fields carry neither.
    return user.get("isActive") is not False and user.get("isDisabled") is not True


async def readable_for_reader(
    graph_provider: IGraphDBProvider,
    node_ids: set[str],
    user_id: str,
    org_id: str,
    *,
    timeout: float | None = None,
    include_placeholders: bool = False,
) -> dict[str, str]:
    """The nodes among ``node_ids`` (records, record groups, apps) the reader may open, each with its
    current name, by the same ``check_access`` as search. The reader and their grants are read once;
    the ids are then checked ``_RECORD_ACCESS_CHUNK`` at a time, ``_RECORD_ACCESS_PARALLEL`` at once,
    each statement under ``timeout``. A chunk that cannot be checked fails the whole answer
    (``PermissionVerificationUnavailableError``), never a part of it; a removed or switched-off
    account raises ``InactiveReaderError``. A placeholder is not a record to read, unless
    ``include_placeholders`` asks for what the reader may browse."""
    if not node_ids or not user_id or not org_id:
        return {}
    from app.edition_config import user_lookup_scope

    try:
        user = await get_caller_user(graph_provider, user_id, raise_on_error=True, **user_lookup_scope(org_id))
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc  # the driver text stays on the cause, off the message
    if user and not _is_live_account(user):
        raise InactiveReaderError(user_id)
    user_key = (user or {}).get("id") or (user or {}).get("_key")
    if not user_key:
        return {}
    limit = {"timeout": timeout} if timeout is not None else {}
    try:
        access = await graph_provider.get_knowledge_hub_access_v3(user_key, org_id, **limit)
    except PermissionVerificationUnavailableError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc  # the driver text stays on the cause, off the message
    ids = sorted(node_ids)
    gate = asyncio.Semaphore(_RECORD_ACCESS_PARALLEL)

    async def one(chunk: list[str]) -> dict[str, str]:
        async with gate:
            found = await graph_provider.check_access(user_key, org_id, node_ids=chunk, access=access, **limit)
        shown = found.node_ids if include_placeholders else found.node_ids - found.placeholder_ids
        return {node_id: found.names.get(node_id, "") for node_id in shown}

    readable: dict[str, str] = {}
    for part in await asyncio.gather(
        *(one(ids[i : i + _RECORD_ACCESS_CHUNK]) for i in range(0, len(ids), _RECORD_ACCESS_CHUNK))
    ):
        readable.update(part)
    return readable


async def _agent_reader_id(
    request: Request, graph_provider: IGraphDBProvider, agent_key: str, viewer_id: str, org_id: str,
) -> str | None:
    """The ``userId`` this agent's knowledge is read as now, decided as a run of it decides it: a service agent's bound
    account, else its creator; the person asking (the viewer) for any other agent. None when nothing is read as it: the
    account or the agent is gone, switched off or of another organization. A deleted agent still names its account, so
    its chats go by that account. A read that fails is a 503, never None."""
    from app.agents.versions import AgentVersionStore, pinned_agent
    from app.api.routes.agent import (
        _assert_agent_belongs_to_caller_org,
        _service_agent_knowledge_user_id,
    )
    from app.modules.agents.caller_policy import get_agent_caller_policy
    from app.services.featureflag.platform_settings import is_agent_harness_on

    try:
        agent = await graph_provider.get_document(
            agent_key, CollectionNames.AGENT_INSTANCES.value, raise_on_error=True,
        )
        if not agent:
            return None
        await _assert_agent_belongs_to_caller_org(agent, graph_provider, org_id, agent_key)
        if not agent.get("isServiceAccount") or not get_agent_caller_policy().service_agents_keep_their_own_access():
            return viewer_id
        # The published binding, as a run takes it: an unpublished draft's decides nothing. Read only, so an agent with
        # no version yet goes by its saved definition and gets none here.
        if await is_agent_harness_on(await get_config_service(request)):
            version = await AgentVersionStore(graph_provider).latest(org_id, agent_key)
            if version is not None:
                agent = pinned_agent(agent, version)
        return await _service_agent_knowledge_user_id(agent, graph_provider, logger, org_id)
    except HTTPException as exc:
        if exc.status_code == 503:
            raise
        # Refused for good (the agent is not of this organization, or its identity is gone, switched off or unnamed).
        return None
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc  # the driver text stays on the cause, off the message


async def _file_names_shown(
    graph_provider: IGraphDBProvider, user_id: str, org_id: str, names: dict[str, str],
) -> dict[str, str]:
    """``names`` as the reader may be told them: a file made in a chat goes by a neutral one while its first version,
    which it was named with, is not open to them."""
    from app.services.artifact_registry.source_access import shown_names

    try:
        return await shown_names(graph_provider, Actor(org_id=org_id, user_id=user_id), names)
    except TimeoutError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc


async def published_to_reader(
    graph_provider: IGraphDBProvider, record_ids: list[str], user_id: str, org_id: str, *, timeout: float,
) -> set[str] | None:
    """Of ``record_ids`` (asked, and not the reader's own to open), those a publication discloses to them now; None when
    that could not be read within ``timeout``: it is said apart, so it takes nothing from what they open themselves."""
    if not record_ids:
        return set()
    from app.harness.knowledge.service import KnowledgePublications

    publications = KnowledgePublications(graph_provider, getattr(graph_provider, "config_service", None))
    try:
        async with asyncio.timeout(timeout):
            return await publications.disclosed(user_id, org_id, record_ids)
    except Exception as exc:
        log_failure(logger, "record_access.publications_unread", exc, include_error_text=False)
        return None


def _stored_org(node: Mapping[str, Any]) -> Any:  # noqa: ANN401
    """The organization a stored node names (its orgId field), not the caller's."""
    return node.get("orgId")


async def deleted_among(graph_provider: IGraphDBProvider, ids: list[str], org_id: str) -> set[str]:
    """Of ``ids`` (asked, and not readable), those whose record is marked deleted, and those that name
    no record, record group or app at all: gone. Said apart from the ones the reader may not open, so an
    answer hidden for them can say that a source was deleted: whether the reader could still open one is not
    known, so it excuses nothing. A lookup that fails says none.

    Only ``org_id``'s nodes are considered: an id that names a node of another organization is answered
    as one that names nothing, whatever the store returns for it. A record or group stored without an
    orgId (a group a sync creates from a record carries none) is the organization's whose app its
    ``connectorId`` names; an app is the organization's by its orgAppRelation edge, unless its orgId names
    another organization. With no organization, nothing is said apart."""
    if not ids or not org_id:
        return set()

    def split(rows: list[dict] | None) -> tuple[dict[str, dict], dict[str, dict]]:
        """The rows of ``org_id``, and those with no orgId, by id."""
        mine: dict[str, dict] = {}
        orgless: dict[str, dict] = {}
        for r in rows or []:
            node_id = r.get("id")
            if not node_id:
                continue
            owner = _stored_org(r)
            if owner == org_id:
                mine[str(node_id)] = r
            elif not owner:
                orgless[str(node_id)] = r
        return mine, orgless

    try:
        records, orgless_records = split(await graph_provider.get_nodes_by_field_in(
            CollectionNames.RECORDS.value, "id", ids, return_fields=["id", "orgId", "connectorId", "isDeleted"],
            raise_on_error=True,
        ))
        pending = [i for i in ids if i not in records]
        groups: dict[str, dict] = {}
        orgless_groups: dict[str, dict] = {}
        if pending:
            groups, orgless_groups = split(await graph_provider.get_nodes_by_field_in(
                CollectionNames.RECORD_GROUPS.value, "id", pending, return_fields=["id", "orgId", "connectorId"],
                raise_on_error=True,
            ))
        connectors = {str(r["connectorId"]) for r in (*orgless_records.values(), *orgless_groups.values()) if r.get("connectorId")}
        candidates = [i for i in pending if i not in groups]
        apps: set[str] = set()
        if candidates or connectors:
            # One org-scoped read answers both: the asked ids that are the caller's apps, and the orgless nodes' connectors.
            rows = await graph_provider.get_org_apps(
                org_id, active_only=False, app_ids=sorted(set(candidates) | connectors), raise_on_error=True,
            )
            apps = {str(a.get("_key") or a.get("id")) for a in rows or [] if _stored_org(a) in (None, "", org_id)}
        records |= {i: r for i, r in orgless_records.items() if str(r.get("connectorId")) in apps}
        groups |= {i: r for i, r in orgless_groups.items() if str(r.get("connectorId")) in apps}
        deleted = {i for i, r in records.items() if r.get("isDeleted") is True}
        rest = [i for i in ids if i not in records and i not in groups and i not in apps]
    except Exception:
        logger.warning("record access: could not tell deleted records apart; none is said to be deleted", exc_info=True)
        return set()
    return deleted | set(rest)


async def _viewer_provenance(
    graph_provider: IGraphDBProvider, record_ids: list[str], org_id: str, viewer_id: str,
    connection_limit: ConnectionLimitBody | None = None,
) -> dict[str, dict[str, Any]]:
    """Display data for records the viewer was just found to read; it fails open to none."""
    if not record_ids:
        return {}
    try:
        from app.edition_config import user_lookup_scope

        # The viewer's user in this org: a person in two orgs has a user in each, with that org's grants.
        viewer = await get_caller_user(graph_provider, viewer_id, raise_on_error=True, **user_lookup_scope(org_id))
    except Exception as exc:
        log_failure(logger, "provenance.read_failed", exc, include_error_text=False, record_count=len(record_ids))
        return {}
    viewer_key = (viewer or {}).get("_key") or (viewer or {}).get("id")
    if not viewer_key:
        return {}
    return await read_provenance(
        record_ids, graph_provider=graph_provider, org_id=org_id, viewer_user_key=viewer_key, logger=logger,
        connection_limit=None if connection_limit is None else connection_limit.model_dump(),
    )


async def _provenance_within(
    seconds: float, graph_provider: IGraphDBProvider, record_ids: list[str], org_id: str, viewer_id: str,
    connection_limit: ConnectionLimitBody | None,
) -> dict[str, dict[str, Any]]:
    """``_viewer_provenance`` within ``seconds`` (what is left of the caller's answer time). Past it the answer goes out
    without provenance: a slow display read must not hold the access answer until Node gives up and hides it."""
    if not record_ids:
        return {}
    if seconds <= 0:
        log_event(logger, "provenance.skipped_out_of_budget", record_count=len(record_ids))
        return {}
    try:
        async with asyncio.timeout(seconds):
            return await _viewer_provenance(graph_provider, record_ids, org_id, viewer_id, connection_limit)
    except TimeoutError:
        log_event(logger, "provenance.skipped_out_of_budget", record_count=len(record_ids))
        return {}


@router.post("/chat/records/access")
async def check_viewer_record_access(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_PERMISSIONS)),
) -> dict[str, Any]:
    """Which of these records the viewer named in the service token may read, by
    the same `check_access` as search and `fetch_record`. Node signs the viewer's
    own ids after authenticating them, so a shared chat is rendered for the person
    looking at it, each readable asked node under its current name. A record only
    published to the viewer is said apart (`published`), never as readable. One request
    answers for every id of one read (up to `RECORD_ACCESS_MAX_IDS`), says which of
    the rest are deleted, and until when (`validUntil`, epoch ms) the answer holds.
    An access check that cannot answer is a 503, never a guess; a viewer whose
    account was removed or switched off is refused (403). With `agentKey` it answers
    for what that agent reads as instead, and says so (`agentKey`), with no names."""
    org_id, viewer_id = _permission_grantor(claims)
    payload = await _parse_body(request, RecordAccessRequest, "Invalid request payload")
    ids = list(dict.fromkeys(r for r in payload.recordIds if r))
    urls = list(dict.fromkeys(u for u in payload.webUrls if u))
    by_url: dict[str, list[str]] = {}
    received = asyncio.get_running_loop().time()
    budget_ends = received + RECORD_ACCESS_BUDGET_SECONDS
    try:
        async with asyncio.timeout(RECORD_ACCESS_BUDGET_SECONDS):
            if urls:
                try:
                    # Deleted records too: a deleted record's address is that record's, as its id is.
                    # Known limit: a record removed outright leaves no row, so its address reads as unmatched
                    # (a web page). Answers that cite it by record id are still hidden; only one that names it
                    # by address alone is not.
                    rows = await graph_provider.get_records_by_weburls(
                        urls, org_id, per_address=_RECORDS_PER_URL_LIMIT, include_deleted=True,
                    )
                except Exception as exc:
                    raise HTTPException(status_code=503, detail="Access check unavailable") from exc
                for row in rows:
                    by_url.setdefault(row.get("webUrl"), []).append(row["id"])
            reader_id: str | None = viewer_id
            if payload.agentKey is not None:
                reader_id = await _agent_reader_id(request, graph_provider, payload.agentKey, viewer_id, org_id)
            readable = {} if reader_id is None else await readable_for_reader(
                graph_provider, set(ids) | {r for rs in by_url.values() for r in rs}, reader_id, org_id,
                timeout=ACCESS_CHECK_READ_TIMEOUT_SECONDS,
                **({"include_placeholders": True} if payload.includePlaceholders else {}),
            )
            if payload.knowledgeLimit is not None and readable:
                limit = payload.knowledgeLimit.model_dump()
                # A limit that names nothing reaches nothing.
                outside = (
                    await outside_connection(graph_provider, viewer_id, org_id, list(readable), limit)
                    if any(limit.values()) else set(readable)
                )
                readable = {r: name for r, name in readable.items() if r not in outside}
            if payload.agentKey is None:  # an agent's answer gives no names
                readable = await _file_names_shown(graph_provider, viewer_id, org_id, readable)
            deleted = await deleted_among(graph_provider, [r for r in ids if r not in readable], org_id)
            # A request limited to some sources reaches only what lies inside them, which a publication does not say.
            # A service agent reads only what is its own to open, so none opens a record to it.
            # Asked of a missing id too: when it can't be read, that is said of every id alike, and never tells one that
            # exists from one that does not.
            closed = [] if payload.knowledgeLimit is not None or payload.agentKey is not None else [
                r for r in ids if r not in readable
            ]
            published = await published_to_reader(
                graph_provider, closed, viewer_id, org_id,
                timeout=min(ACCESS_CHECK_READ_TIMEOUT_SECONDS, (budget_ends - asyncio.get_running_loop().time()) / 2),
            )
    except InactiveReaderError as exc:
        raise HTTPException(status_code=403, detail="The reader's account is not active") from exc
    except (TimeoutError, PermissionVerificationUnavailableError, SelectionTooLargeError) as exc:
        raise HTTPException(status_code=503, detail="Access check unavailable") from exc
    accessible = [r for r in ids if r in readable]
    now = asyncio.get_running_loop().time()
    provenance_ends = min(budget_ends, (
        received + payload.answerWithinMs / 1000 if payload.answerWithinMs is not None
        else now + PROVENANCE_DEFAULT_SECONDS
    ))
    provenance = (
        {"provenance": await _provenance_within(
            provenance_ends - now,
            graph_provider, accessible, org_id, viewer_id,
            # The token's own limit narrows the folder trails too when Node named no connected app.
            payload.connectionLimit if payload.connectionLimit is not None else (
                None if payload.knowledgeLimit is None else ConnectionLimitBody(**payload.knowledgeLimit.model_dump())
            ),
        )}
        if "provenance" in payload.include and payload.agentKey is None else {}
    )
    return {
        **provenance,
        # Whose access this answers for, when not the viewer's: the caller takes no other answer for it.
        **({} if payload.agentKey is None else {"agentKey": payload.agentKey}),
        "accessible": accessible,
        # Not theirs to open, but published to them: the viewer's own answer made from one stays theirs meanwhile.
        "published": [r for r in closed if published is not None and r in published and r not in deleted],
        # Not theirs to open, and whether one is published to them could not be read.
        "publishedUnread": closed if published is None else [],
        # Current names, only of the asked nodes the viewer may open, so a shared chat names them as they are now.
        "names": {} if payload.agentKey is not None else {r: readable[r] for r in ids if r in readable},
        "accessibleUrls": [
            u for u in urls
            if by_url.get(u)
            # A full page means records may be cut off, so the address is not trusted.
            and len(by_url[u]) < _RECORDS_PER_URL_LIMIT
            and all(r in readable for r in by_url[u])
        ],
        # An address no record is stored at (a public web page): not a record to lose.
        "unmatchedUrls": [u for u in urls if not by_url.get(u)],
        "deleted": [r for r in ids if r in deleted],
        "validUntil": get_epoch_timestamp_in_ms() + RECORD_ACCESS_VALID_MS,
    }


@router.post("/chat/attachments/permissions")
async def grant_attachment_permissions(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_PERMISSIONS)),
) -> dict[str, Any]:
    """Grant READER on chat attachment records to the users a conversation was shared with."""
    org_id, grantor_user_id = _permission_grantor(claims)
    payload = await _parse_body(request, AttachmentPermissionRequest, "Invalid request payload")
    try:
        record_ids = await _grantor_chat_attachments(graph_provider, org_id, grantor_user_id, payload.recordIds)
        granted = await _grant_reader_permissions(
            graph_provider, org_id, grantor_user_id, payload.userIds, record_ids
        )
        return {"granted": granted}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("share these attachments")) from e


@router.delete("/chat/attachments/permissions")
async def revoke_attachment_permissions(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_PERMISSIONS)),
) -> dict[str, Any]:
    """Revoke READER on chat attachment records from users a conversation was unshared from, or with
    ``allReaders`` from everyone it gave access to (its delete)."""
    org_id, grantor_user_id = _permission_grantor(claims)
    payload = await _parse_body(request, AttachmentPermissionRequest, "Invalid request payload")
    try:
        record_ids = await _grantor_chat_attachments(graph_provider, org_id, grantor_user_id, payload.recordIds)
        user_ids = (
            await _with_all_readers(graph_provider, payload.userIds, record_ids) if payload.allReaders else payload.userIds
        )
        revoked = await _revoke_reader_permissions(
            graph_provider, org_id, grantor_user_id, user_ids, record_ids
        )
        return {"revoked": revoked}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("unshare these attachments")) from e


@router.post("/chat/artifacts/permissions")
async def grant_artifact_permissions(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_PERMISSIONS)),
) -> dict[str, Any]:
    """Reconcile READER on a conversation's artifacts for the users it is shared
    with. Node calls this on share, and on each non-owner's first-page load so
    artifacts created after the share are caught up. A user gets READER only on
    the artifacts `ArtifactViewerAccess` finds readable for them (SS0); READER
    on every other artifact is revoked, which also removes edges granted before
    the check existed. OWNER edges are never touched."""
    org_id, grantor_user_id = _permission_grantor(claims)
    payload = await _parse_body(request, ArtifactPermissionRequest, "Invalid request payload")
    if not payload.userIds:
        return {"granted": 0, "revoked": 0}

    try:
        record_ids = await _get_artifact_record_ids_for_conversation(
            graph_provider, org_id, payload.conversationId
        )
        if not record_ids:
            return {"granted": 0, "revoked": 0}
        viewer_access = artifact_viewer_access(graph_provider)
        granted = revoked = 0
        for user_id in dict.fromkeys(payload.userIds):
            statuses = await viewer_access.decide(Actor(org_id=org_id, user_id=user_id), record_ids)
            readable = [rid for rid in record_ids if statuses.get(rid) == "readable"]
            hidden = [rid for rid in record_ids if statuses.get(rid) != "readable"]
            granted += await _grant_reader_permissions(graph_provider, org_id, grantor_user_id, [user_id], readable)
            revoked += await _revoke_reader_permissions(graph_provider, org_id, grantor_user_id, [user_id], hidden)
        logger.info(
            "artifacts.permissions_reconciled users=%d artifacts=%d granted=%d revoked=%d",
            len(dict.fromkeys(payload.userIds)),
            len(record_ids),
            granted,
            revoked,
        )
        return {"granted": granted, "revoked": revoked}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("share this conversation's artifacts")) from e


@router.delete("/chat/artifacts/permissions")
async def revoke_artifact_permissions(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_PERMISSIONS)),
) -> dict[str, Any]:
    """Revoke READER on a conversation's artifacts from users it was unshared from, or with ``allReaders``
    from everyone it gave access to (its delete)."""
    org_id, grantor_user_id = _permission_grantor(claims)
    payload = await _parse_body(request, ArtifactPermissionRequest, "Invalid request payload")
    if not payload.userIds and not payload.allReaders:
        return {"revoked": 0}

    try:
        record_ids = await _get_artifact_record_ids_for_conversation(
            graph_provider, org_id, payload.conversationId
        )
        user_ids = (
            await _with_all_readers(graph_provider, payload.userIds, record_ids) if payload.allReaders else payload.userIds
        )
        revoked = await _revoke_reader_permissions(
            graph_provider, org_id, grantor_user_id, user_ids, record_ids
        )
        return {"revoked": revoked}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("unshare this conversation's artifacts")) from e


class ArtifactEraseRequest(BaseModel):
    """What to erase: one conversation's artifacts, or drafts discarded before a time. Never the org."""

    model_config = ConfigDict(extra="forbid")

    conversationId: str | None = Field(default=None, min_length=1, max_length=128)
    discardedBefore: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _one_selector(self) -> "ArtifactEraseRequest":
        if (self.conversationId is None) == (self.discardedBefore is None):
            raise ValueError("exactly one of conversationId and discardedBefore")
        return self


@router.post("/chat/artifacts/erase")
async def erase_artifacts(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(get_config_service),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_ERASE)),
) -> dict[str, Any]:
    """Erase a deleted conversation's artifacts, or collect discarded drafts (E7, T5).

    Node signs the org into the service token after the conversation's delete
    committed; the body names only what to erase. Repeatable: Node calls again
    while `remaining`, and after a crash.
    """
    org_id = bound_org_id()
    if not org_id:
        raise HTTPException(status_code=400, detail="Service token must carry orgId")
    payload = await _parse_body(request, ArtifactEraseRequest, "Invalid request payload")
    try:
        container: QueryAppContainer = request.app.container
        eraser = ArtifactEraser(
            graph_provider,
            BlobStorage(logger=container.logger(), config_service=config_service, graph_provider=graph_provider),
        )
        uploads = candidates = learned = 0
        if payload.conversationId is not None:
            report = await eraser.erase_conversation(org_id, payload.conversationId)
            remaining = report.remaining
            if not remaining:
                # Uploads into the conversation no message carried (and those it did), and skill candidates learned
                # from it (CLEANUP-G5, CLEANUP-G7): Node's artifacts step repeats this call while `remaining`.
                blob_storage = BlobStorage(
                    logger=container.logger(), config_service=config_service, graph_provider=graph_provider,
                )
                swept = await AttachmentEraser(
                    graph_provider,
                    blob_storage,
                    lambda user_id, record_ids: _records_owned_by(graph_provider, org_id, user_id, record_ids),
                ).erase_conversation_uploads(org_id, payload.conversationId)
                candidates, more_candidates = await erase_session_skill_candidates(
                    graph_provider, org_id, payload.conversationId,
                )
                # Skills its runs wrote go with it, as its memories do (FOLLOWUPS1-1).
                learned, more_learned = await erase_session_learned_skills(
                    graph_provider, org_id, payload.conversationId,
                )
                uploads = swept.attachments
                remaining = swept.remaining or more_candidates or more_learned
        else:
            report = await eraser.collect_discarded(org_id, payload.discardedBefore or 0)
            remaining = report.remaining
        logger.info(
            "artifacts.erased selector=%s artifacts=%d blobs=%d uploads=%d skillCandidates=%d learnedSkills=%d "
            "remaining=%s",
            "conversation" if payload.conversationId is not None else "discarded",
            report.artifacts,
            report.blobs,
            uploads,
            candidates,
            learned,
            remaining,
        )
        return {
            "artifacts": report.artifacts,
            "blobs": report.blobs,
            "uploads": uploads,
            "skillCandidates": candidates,
            "learnedSkills": learned,
            "remaining": remaining,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("erase these artifacts")) from e


class ArtifactRedactRequest(BaseModel):
    """Records deleted from the org, and the runs that read them: their artifacts lose their content. Never the org."""

    model_config = ConfigDict(extra="forbid")

    recordIds: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(min_length=1, max_length=200)
    runIds: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(default_factory=list, max_length=5000)
    # The last artifact key the previous page looked at.
    after: str | None = Field(default=None, min_length=1, max_length=256)


@router.post("/chat/artifacts/redact")
async def redact_artifacts(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(get_config_service),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_ERASE)),
) -> dict[str, Any]:
    """One page of a record delete's artifacts: each made from a deleted record, or by a run that read one, keeps a
    tombstone and loses its content (every version's bytes). Node calls again from ``next`` until it is null; a
    failure answers 500 and nothing of that artifact is marked, so the retry finds it again."""
    org_id = bound_org_id()
    if not org_id:
        raise HTTPException(status_code=400, detail="Service token must carry orgId")
    payload = await _parse_body(request, ArtifactRedactRequest, "Invalid request payload")
    try:
        container: QueryAppContainer = request.app.container
        report = await ArtifactEraser(
            graph_provider,
            BlobStorage(logger=container.logger(), config_service=config_service, graph_provider=graph_provider),
        ).redact_records(org_id, payload.recordIds, payload.runIds, after=payload.after)
        logger.info("artifacts.redacted artifacts=%d blobs=%d more=%s", report.artifacts, report.blobs, report.next is not None)
        return {"artifacts": report.artifacts, "blobs": report.blobs, "next": report.next}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("remove these artifacts' content")) from e


class OrgEraseRequest(BaseModel):
    """One page of a deleted org's erasure (CLEANUP-G1). Never the org: that is the token's."""

    model_config = ConfigDict(extra="forbid", strict=True)

    pageLimit: int = Field(default=ORG_ERASE_PAGE, ge=1, le=200)


@router.post("/chat/org/erase")
async def erase_org(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(get_config_service),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_ERASE)),
) -> dict[str, Any]:
    """Erase one page of what the query service holds for a deleted org (CLEANUP-G1).

    Node calls it when the org is deleted and from the org's erasure job once every session's erasure completed, again while
    `remaining` and after a crash: artifacts, then chat attachments (sent or not), then skill candidates,
    then agent versions, then memory's chat nodes.
    """
    org_id = bound_org_id()
    if not org_id:
        raise HTTPException(status_code=400, detail="Service token must carry orgId")
    payload = await _parse_body(request, OrgEraseRequest, "Invalid request payload")
    try:
        container: QueryAppContainer = request.app.container
        report = await erase_org_page(
            graph_provider,
            BlobStorage(logger=container.logger(), config_service=config_service, graph_provider=graph_provider),
            org_id,
            page=payload.pageLimit,
        )
        logger.info(
            "org.erased_page artifacts=%d attachments=%d blobs=%d skillCandidates=%d agentVersions=%d chatNodes=%d remaining=%s",
            report.artifacts, report.attachments, report.blobs, report.skill_candidates, report.agent_versions,
            report.chat_nodes, report.remaining,
        )
        return {
            "attachments": report.attachments,
            "artifacts": report.artifacts,
            "blobs": report.blobs,
            "skillCandidates": report.skill_candidates,
            "agentVersions": report.agent_versions,
            "remaining": report.remaining,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("erase this organization's chat data")) from e


@router.post("/chat/org/memory-entries")
async def org_memory_entries(
    retrieval_service: RetrievalService = Depends(get_retrieval_service),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_ERASE)),
) -> dict[str, int]:
    """How many entries the memory index still holds for a deleted org. Counted only: the harness worker's hourly round deletes
    them, and Node's org erasure job does not end before this is 0."""
    org_id = bound_org_id()
    if not org_id:
        raise HTTPException(status_code=400, detail="Service token must carry orgId")
    try:
        left = await count_fixed_name_points(org_id, retrieval_service.collection_registry, retrieval_service.vector_db_service)
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("count this organization's memory entries")) from e
    return {"left": left}


class TraceEraseRequest(BaseModel):
    """A conversation being erased and its runs, whose Opik traces go (cleanup audit, Opik item)."""

    model_config = ConfigDict(extra="forbid")

    conversationId: str = Field(pattern=OPIK_SAFE_ID_PATTERN)
    runIds: list[Annotated[str, Field(pattern=OPIK_SAFE_ID_PATTERN)]] = Field(default_factory=list, max_length=50)


@router.post("/chat/traces/erase")
async def erase_traces(
    request: Request,
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_ERASE)),
) -> dict[str, Any]:
    """Delete a conversation's Opik traces, by its thread and its runs. Repeatable.

    Opik off: nothing was sent, nothing to ask. Opik failing: 503, and Node's erasure step retries.
    """
    org_id = bound_org_id()
    if not org_id:
        raise HTTPException(status_code=400, detail="Service token must carry orgId")
    payload = await _parse_body(request, TraceEraseRequest, "Invalid request payload")
    store = opik_trace_store()
    if store is None:
        return {"traces": 0, "configured": False}
    try:
        traces = await erase_conversation_traces(store, org_id, payload.conversationId, payload.runIds)
    except Exception as exc:
        logger.warning("traces.erase_failed errorType=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Opik could not be asked to delete the traces") from exc
    logger.info("traces.erased traces=%d", traces)
    return {"traces": traces, "configured": True}


class AttachmentSentRequest(BaseModel):
    """Uploads a committed message carries, and its conversation (CLEANUP-G5)."""

    model_config = ConfigDict(extra="forbid")

    conversationId: str | None = Field(default=None, min_length=1, max_length=128)
    recordIds: list[str] = Field(min_length=1, max_length=ATTACHMENT_ERASE_PAGE)


@router.post("/chat/attachments/sent")
async def mark_attachments_sent(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_ERASE)),
) -> dict[str, Any]:
    """Node's unsent-upload collector marks the listed uploads it found a message naming, so they are never listed
    again or erased with a conversation as unsent (CLEANUP-G5).

    Repeatable; ids that are not this org's chat attachments are ignored.
    """
    org_id = bound_org_id()
    if not org_id:
        raise HTTPException(status_code=400, detail="Service token must carry orgId")
    payload = await _parse_body(request, AttachmentSentRequest, "Invalid request payload")
    try:
        marked = await mark_sent(graph_provider, org_id, payload.recordIds, payload.conversationId)
        return {"marked": marked}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("mark these uploads as sent")) from e


class UnsentUploadsRequest(BaseModel):
    """A page of the token's org's uploads no message has been found carrying, uploaded before ``before``."""

    model_config = ConfigDict(extra="forbid")

    before: int = Field(ge=0)
    limit: int = Field(ge=1, le=ATTACHMENT_ERASE_PAGE)
    after: str | None = Field(default=None, min_length=1, max_length=128)


@router.post("/chat/attachments/unsent")
async def list_unsent_attachments(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_ERASE)),
) -> dict[str, Any]:
    """Node's unsent-upload collector (CLEANUP-G5) reads uploads still awaiting a message, decides which no message
    names, and erases those through ``/chat/attachments/erase`` with the ``ownerId`` given here. ``next`` is the
    cursor to pass as ``after`` while ``remaining``.
    """
    org_id = bound_org_id()
    if not org_id:
        raise HTTPException(status_code=400, detail="Service token must carry orgId")
    payload = await _parse_body(request, UnsentUploadsRequest, "Invalid request payload")
    try:
        page = await list_unsent(graph_provider, org_id, payload.before, payload.limit, after=payload.after)
        return {
            "uploads": [
                {"recordId": u.record_id, "ownerId": u.owner_id, "conversationId": u.conversation_id} for u in page.uploads
            ],
            "remaining": page.remaining,
            "next": page.next,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("list the uploads waiting for a message")) from e


class AttachmentEraseItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recordId: str = Field(min_length=1, max_length=128)
    ownerId: str = Field(min_length=1, max_length=128)
    onlyIfRecorded: bool = False


class AttachmentEraseRequest(BaseModel):
    """The chat attachments a deleted conversation's messages carried, each with the message's sender. Never the org."""

    model_config = ConfigDict(extra="forbid")

    attachments: list[AttachmentEraseItem] = Field(min_length=1, max_length=ATTACHMENT_ERASE_PAGE)


@router.post("/chat/attachments/erase")
async def erase_attachments(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(get_config_service),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_ERASE)),
) -> dict[str, Any]:
    """Erase a deleted conversation's chat attachments (QA15-F4): records, files, edges and stored bytes.

    Node's conversation erasure step calls it before it deletes the messages
    that name them, again after a crash. An attachment another user uploaded,
    or a record that is not an upload, is refused and counted, never deleted.
    ``removed`` names what is gone, so Node can mark it in other conversations.
    """
    org_id = bound_org_id()
    if not org_id:
        raise HTTPException(status_code=400, detail="Service token must carry orgId")
    payload = await _parse_body(request, AttachmentEraseRequest, "Invalid request payload")
    try:
        container: QueryAppContainer = request.app.container
        eraser = AttachmentEraser(
            graph_provider,
            BlobStorage(logger=container.logger(), config_service=config_service, graph_provider=graph_provider),
            lambda user_id, record_ids: _records_owned_by(graph_provider, org_id, user_id, record_ids),
        )
        report = await eraser.erase(
            org_id, [
                AttachmentRef(record_id=item.recordId, owner_id=item.ownerId, only_if_recorded=item.onlyIfRecorded)
                for item in payload.attachments
            ]
        )
        logger.info(
            "attachments.erased attachments=%d blobs=%d refused=%d unrecorded=%d",
            report.attachments, report.blobs, report.refused, report.unrecorded,
        )
        return {
            "attachments": report.attachments,
            "blobs": report.blobs,
            "refused": report.refused,
            "unrecorded": report.unrecorded,
            "removed": list(report.removed),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("erase these attachments")) from e


class ArtifactCopyItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifactId: str = Field(min_length=1, max_length=128)
    version: int | None = Field(default=None, ge=1)


class ArtifactCopyBody(BaseModel):
    """Which artifact versions of one conversation to copy into another. Never the org or the user."""

    model_config = ConfigDict(extra="forbid")

    fromConversationId: str = Field(min_length=1, max_length=128)
    toConversationId: str = Field(min_length=1, max_length=128)
    artifacts: list[ArtifactCopyItem] = Field(min_length=1, max_length=COPY_LIMIT)

    @model_validator(mode="after")
    def _distinct_conversations(self) -> "ArtifactCopyBody":
        if self.fromConversationId == self.toConversationId:
            raise ValueError("an artifact is copied into another conversation")
        return self


@router.post("/chat/artifacts/copy")
async def copy_artifacts(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(get_config_service),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONVERSATION_FORK)),
) -> dict[str, Any]:
    """Copy artifact versions into a private fork of their conversation (SS3).

    Node signs the forker's `userId` and `orgId` into the service token after
    deciding which versions the forker may see; the registry still copies only
    what that user may read. Repeatable: a retry answers the copies already made.
    """
    org_id, user_id = _permission_grantor(claims)
    payload = await _parse_body(request, ArtifactCopyBody, "Invalid request payload")
    try:
        container: QueryAppContainer = request.app.container
        blob_store = BlobStorage(logger=container.logger(), config_service=config_service, graph_provider=graph_provider)
        copier = ArtifactCopier(ArtifactRegistryService(graph_provider, blob_store), graph_provider)
        outcomes = await copier.copy(
            actor=Actor(org_id=org_id, user_id=user_id),
            from_conversation_id=payload.fromConversationId,
            to_conversation_id=payload.toConversationId,
            refs=[CopyRequest(item.artifactId, item.version) for item in payload.artifacts],
        )
        return {
            "copies": [
                {
                    "artifactId": outcome.artifact_id,
                    "version": outcome.version,
                    "copy": (
                        {"artifactId": outcome.copy_id, "documentId": outcome.document_id, "version": outcome.copy_version}
                        if outcome.copy_id is not None
                        else None
                    ),
                    **({"reason": outcome.reason} if outcome.reason is not None else {}),
                }
                for outcome in outcomes
            ]
        }
    except HTTPException:
        raise
    except Exception as e:
        # A copy can stop between its writes, and a retry with the same ids then answers that partial copy as made.
        failure = HTTPException(status_code=500, detail=action_failed("copy these artifacts"))
        failure.retry_safe = False  # type: ignore[attr-defined]  # so the request log's hand-over keeps it a 500
        raise failure from e


# Node's conversation routes (conversation:chat) and agent conversation routes
# (agent:execute) both forward here with the caller's token.
@router.delete(
    "/chat/attachments/{record_id}",
    status_code=204,
    dependencies=[Depends(require_scopes(OAuthScopes.CONVERSATION_CHAT, OAuthScopes.AGENT_EXECUTE))],
)
async def delete_chat_attachment(
    record_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(get_config_service),
) -> None:
    """Delete a previously uploaded chat attachment.

    Called fire-and-forget from the frontend when the user removes an attachment
    chip after its upload has completed.  Errors are intentionally swallowed on
    the client side so the UI is never blocked, but we still clean up graph
    nodes and edges here on a best-effort basis.

    The attachment created by ``upload_chat_attachments`` consists of:
    - A RECORDS node  (key == record_id)
    - A FILES node    (key == record_id, same key by convention)
    - IS_OF_TYPE edge  RECORDS/record_id -> FILES/record_id
    - PERMISSION edge(s)  USERS/… -> RECORDS/record_id

    The stored file and parsed-block documents go first (CLEANUP-G5), then the
    FILES node and the RECORDS node with every edge touching it.
    """
    try:
        org_id, caller_key, _ = await _attachment_caller(request, graph_provider)

        record = await graph_provider.get_document(record_id, CollectionNames.RECORDS.value)
        # record_id comes from the client: only a chat attachment, and only by its
        # uploader, or any member could delete any record in the org (KB and
        # connector records included). One answer for a missing id, another org's
        # record and one that is not the caller's, so the id is never confirmed.
        if (
            not record
            or record.get("connectorName") != Connectors.ATTACHMENTS.value
            or not is_chat_attachment(record, org_id)
            or not await _owned_chat_attachments(graph_provider, org_id, caller_key, [record_id])
        ):
            raise HTTPException(status_code=404, detail="Attachment not found")
        # A sent message still shows this attachment; it goes with that conversation's purge.
        try:
            # An upload whose record names no uploader is sent without one: any message that shows it keeps it.
            carried = await NodeCarriedLookup(config_service)(org_id, [record_id], recorded_uploaders([(record_id, record)]))
        except CarriedLookupError as exc:
            raise HTTPException(status_code=503, detail="Attachment use check unavailable") from exc
        if record_id in carried:
            raise HTTPException(status_code=409, detail="The attachment is part of a sent message")

        container: QueryAppContainer = request.app.container
        eraser = AttachmentEraser(
            graph_provider,
            BlobStorage(logger=container.logger(), config_service=config_service, graph_provider=graph_provider),
            lambda user_id, record_ids: _records_owned_by(graph_provider, org_id, user_id, record_ids),
        )
        await eraser.erase_record(org_id, record_id, record)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=action_failed("remove this attachment")) from e


async def _load_user_doc(graph_provider: IGraphDBProvider, user_id: str | None, org_id: str | None) -> dict | None:
    """Deferred so the graph call happens inside the coroutine, not when the
    task is created — enrichment is best-effort and its failures are handled
    by the caller's `gather(..., return_exceptions=True)`."""
    if not user_id:
        return None
    return await get_caller_user(graph_provider, user_id, org_id=org_id)


async def _load_org_doc(graph_provider: IGraphDBProvider, org_id: str | None) -> dict | None:
    """See :func:`_load_user_doc`."""
    if not org_id:
        return None
    return await graph_provider.get_document(org_id, CollectionNames.ORGS.value)


async def load_system_prompts(
    config_service: ConfigurationService, logger_: Any,
) -> dict[str, Any]:
    """System prompts from the dedicated key, falling back to the legacy
    aiModels blob for OSS deployments that haven't migrated yet."""
    try:
        sp_raw = await config_service.get_config(
            config_node_constants.SYSTEM_PROMPTS.value, use_cache=True,
        )
        if sp_raw:
            return sp_raw
        ai_raw = await config_service.get_config(
            config_node_constants.AI_MODELS.value, use_cache=True,
        )
        if ai_raw:
            return {
                k: ai_raw[k]
                for k in ("customSystemPrompt", "customSystemPromptWebSearch", "customSystemPromptAgent")
                if k in ai_raw
            }
    except SecretUnavailable as e:
        # An optional customization, read for every chat: unreadable is answered with the built-in prompts, never a
        # broken stream. Nothing here is written back.
        logger_.warning("The custom system prompts cannot be read (%s); using the built-in prompts", e.reason)
    except Exception:
        logger_.debug("Could not load system prompts config", exc_info=True)
    return {}


def _chat_principal(request: Request) -> Principal:
    try:
        return principal_from_request_user(getattr(request.state, "user", None))
    except Exception:
        logger.warning("could not derive the caller's identity for the model gateway", exc_info=True)
        return service_principal(UNATTRIBUTED_SERVICE)


async def _generate_chat_stream_via_agent_loop(
    request: Request,
    query_info: "ChatQuery",
    retrieval_service: RetrievalService,
    graph_provider: IGraphDBProvider,
    config_service: ConfigurationService,
    cancellation_registry: RunCancellationRegistry | None = None,
    resolved: ResolvedTurn | None = None,
) -> AsyncGenerator[str, None]:
    """Run the chat stream with the caller bound as the identity for model calls.

    Bound here, inside the generator, because the binding has to live in the
    task that iterates it: ``StreamingResponse`` and ``collect_stream_outcome``
    both drive it from one task, and work the stream spawns (tools, sub-agents)
    copies the context at creation.
    """
    async with call_scope(
        _chat_principal(request),
        Workload.CHAT,
        config_service=config_service,
        container=getattr(request.app, "container", None),
        conversation_id=query_info.conversationId,
    ):
        try:
            async with aclosing(
                _stream_chat_via_agent_loop(
                    request=request,
                    query_info=query_info,
                    retrieval_service=retrieval_service,
                    graph_provider=graph_provider,
                    config_service=config_service,
                    cancellation_registry=cancellation_registry,
                    resolved=resolved,
                )
            ) as inner:
                async for event in inner:
                    yield event
        except Exception as exc:
            # A turn that failed outside the agent loop (attachment check, prompts, the
            # bridge's own setup) still gets its end line; the error propagates as before.
            log_turn_end(
                logger, "error", exc=exc, code=classify_exception(exc)[0], run_id=query_info.runId,
                kind="chat", user=getattr(request.state, "user", None),
            )
            raise


async def _stream_chat_via_agent_loop(
    request: Request,
    query_info: "ChatQuery",
    retrieval_service: RetrievalService,
    graph_provider: IGraphDBProvider,
    config_service: ConfigurationService,
    cancellation_registry: RunCancellationRegistry | None = None,
    resolved: ResolvedTurn | None = None,
) -> AsyncGenerator[str, None]:
    """Adapts a validated `ChatQuery` + the authenticated request into the
    plain-dict `query_info`/`user_info` contract `chat_modes.run_chat_stream()`
    expects (see that module's docstring for why it never sees `ChatQuery`
    or `Request` directly -- avoids both a circular import and coupling the
    agents layer to FastAPI), then streams straight from it.

    Tool calling is left on for every provider, including Ollama: without it,
    `internal_search` can never reach the `fetch_full_record` tool the agent
    loop registers mid-run, so full-record retrieval would silently degrade
    to snippet-only answers. Models that genuinely can't bind tools surface
    that as a normal LLM-call error from within the agent loop, same as any
    other provider misconfiguration."""
    container = request.app.container
    logger_ = container.logger()
    user = getattr(request.state, "user", {}) or {}
    org_id = user.get("orgId")
    user_id = user.get("userId")
    protocol = resolve_protocol(query_info.protocol, request)

    # `codeVectorScope: summary` before the indexed code files are marked for it is refused, as /search is: a clear coded error frame
    # (the non-streaming route turns it into a 422), not a search that goes on without the scope.
    if query_info.codeVectorScope == "summary" and not await symbol_units_marked(config_service):
        log_turn_end(logger_, "error", error_class="bad_request", code="code_vector_scope_not_ready", run_id=query_info.runId)
        evt = frame(AGUIEventType.RUN_ERROR, message=SCOPE_NOT_READY_MESSAGE, code="code_vector_scope_not_ready")
        yield f"event: {evt['event']}\ndata: {json.dumps(evt['data'])}\n\n"
        return

    chat_extension = get_chat_extension()
    preflight = await chat_extension.preflight(
        query_info, graph_provider=graph_provider, config_service=config_service,
        user_id=user_id, org_id=org_id, logger=logger_,
    )
    if preflight is not None:
        async for chunk in preflight:
            yield chunk
        return

    # LLM init, system prompts, user/org enrichment, and the entity vector
    # store are independent of each other and all sit before the first
    # streamed byte, so they run as one wave instead of serial round trips.
    async def _turn_model() -> tuple[ChatProfile, Any]:
        # The AI mode first: it decides how the model is built, and a mode that cannot be decided sends nothing.
        model_key = await _selected_model_key(config_service, query_info.modelKey, query_info.modelName)
        profile = await chat_profile(config_service, org_id, model_key)
        return profile, await get_llm_for_chat(
            config_service, query_info.modelKey, query_info.modelName, query_info.chatMode,
            reasoning_effort=profile.reasoning_effort(query_info.reasoningEffort),
        )

    llm_task = asyncio.ensure_future(_turn_model())
    prompts_task = asyncio.ensure_future(load_system_prompts(config_service, logger_))
    user_doc_task = asyncio.ensure_future(_load_user_doc(graph_provider, user_id, org_id))
    org_doc_task = asyncio.ensure_future(_load_org_doc(graph_provider, org_id))
    user_context_flag_task = asyncio.ensure_future(is_user_context_enabled(config_service))
    # Optional — backs the knowledgegraph search_entities /
    # find_records_by_entity tools. When unavailable those tools are simply
    # not granted, rather than blocking chat.
    entity_vector_store_task = asyncio.ensure_future(
        load_entity_vector_store(container, logger_, org_id)
    )
    background_tasks = [
        prompts_task, user_doc_task, org_doc_task,
        user_context_flag_task, entity_vector_store_task,
    ]

    try:
        turn_profile, llm_bundle = await llm_task
        if not llm_bundle or llm_bundle[0] is None:
            raise LLMNotConfiguredError(LLM_MISSING_FOR_CHAT)
        llm, model_config, ai_models_config = llm_bundle
    except Exception as exc:
        for pending in background_tasks:
            pending.cancel()
        await asyncio.gather(*background_tasks, return_exceptions=True)
        log_turn_end(
            logger_, "error", exc=exc, code="llm_initialization_failed", run_id=query_info.runId, kind="chat", user=user,
        )
        error_code, user_message = classify_exception(exc)
        if error_code == "unknown":
            user_message = CHAT_MODEL_START_FAILED
        if protocol == "agui":
            # A Private AI mode's refusal of the model keeps its own code (`AI_MODE_PLACEMENT_REFUSED`), as the
            # agent route's stream does: the same request gets the same refusal.
            refusal = getattr(exc, "code", None) if isinstance(exc, ModelNotAllowedError) else None
            evt = frame(AGUIEventType.RUN_ERROR, **with_unopened_provenance({
                "message": user_message,
                "code": refusal if isinstance(refusal, str) and refusal else "llm_initialization_failed",
            }))
            yield f"event: {evt['event']}\ndata: {json.dumps(evt['data'])}\n\n"
        else:
            yield create_sse_event("error", with_unopened_provenance({"error": user_message}))
        return

    system_prompts_config: dict[str, Any] = await prompts_task

    policy = resolve_chat_mode_policy(query_info.chatMode)
    is_multimodal_llm = bool(model_config.get("isMultimodal"))
    context_length = turn_profile.window(model_config.get("contextLength") or DEFAULT_CONTEXT_LENGTH)
    configured_window = _shaping_window(turn_profile, model_config.get("contextLength"), context_length)

    # When the request carries agentCapabilities and we're in agent mode,
    # build a capabilities-aware policy instead of the static AGENT_POLICY.
    chat_mode_str = (query_info.chatMode or "").strip().lower()
    if chat_mode_str == "agent" or chat_mode_str.startswith("agent:"):
        raw_caps = query_info.agentCapabilities
        if raw_caps and isinstance(raw_caps, dict):
            caps = AgentCapabilities(
                internal_search=bool(raw_caps.get("internalSearch", True)),
                web_search=bool(raw_caps.get("webSearch", True)),
                deep_search=bool(raw_caps.get("deepSearch", False)),
            )
            policy = resolve_agent_policy(caps)
    policy = _turn_policy(policy, query_info.agentCapabilities, turn_profile)

    # strictScope rides along inside `filters` (not a separate top-level key)
    # so every downstream consumer that already forwards `filters` straight
    # into `get_accessible_virtual_record_ids` picks it up for free.
    effective_filters: dict[str, Any] = dict(query_info.filters or {})
    if query_info.strictScope:
        effective_filters["strictScope"] = True

    extension_fields = chat_extension.query_fields(query_info)
    attachments, previous_conversations = await keep_accessible_attachments(
        graph_provider,
        org_id=org_id,
        user_id=user_id,
        is_service_account=bool(user.get("isServiceAccount")),
        attachments=query_info.attachments,
        # The edition may rewrite the history the run reads (shared-chat rows): filter that copy.
        previous_conversations=extension_fields.pop("previous_conversations", query_info.previousConversations),
        logger=logger_,
        connection_sources=connection_limit(user),
        conversation_id=query_info.conversationId,
        acl_version=query_info.aclVersion,
    )
    query_dict = {
        "query": query_info.query,
        "limit": query_info.limit,
        "previous_conversations": previous_conversations,
        "historyLabel": query_info.historyLabel,
        "sourcesGiven": query_info.sourcesGiven,
        "thisRunFilesOnly": query_info.thisRunFilesOnly,
        "filters": effective_filters,
        "allowedFilters": query_info.allowedFilters,
        "connectionLimit": connection_limit(user),
        "retrievalMode": query_info.retrievalMode,
        "quickMode": query_info.quickMode,
        "chatMode": query_info.chatMode,
        "timezone": query_info.timezone,
        "currentTime": query_info.currentTime,
        "conversationId": query_info.conversationId,
        "projectInstructions": query_info.projectInstructions,
        "projectId": query_info.projectId,
        "attachments": attachments,
        "enableRecordIdShortening": query_info.enableRecordIdShortening,
        "includeRetrievalContext": query_info.includeRetrievalContext,
        "keywordSearchBudget": query_info.keywordSearchBudget,
        TURN_TIME_RANGE_KEY: request_turn_time_range(query_info),
        "codeVectorScope": query_info.codeVectorScope,
        "runId": query_info.runId,
        "aclVersion": query_info.aclVersion,
        "is_service_account": bool(user.get("isServiceAccount")),
        # The request's authenticated caller, never the identity the agent runs as.
        "cache_principal_id": cache_principal(user, query_info.callerEmail),
        "resolvedFlowRules": resolved.flow if resolved is not None else None,
        "scheduleFiring": scheduled_turn(request.headers),
        "nodeFeatures": chat_features(request.headers),
        "nodeAuthorization": request.headers.get("authorization"),
        "canWriteSkills": not token_lacks_scope(user, OAuthScopes.SKILL_WRITE),
    }
    query_dict.update(extension_fields)
    user_info = {
        "userId": user_id,
        "orgId": org_id,
        "userEmail": user.get("email") or "",
        "sendUserInfo": send_user_info_param(request),
        "isServiceAccount": bool(user.get("isServiceAccount")),
    }

    user_doc, org_doc, user_context_flag = await asyncio.gather(
        user_doc_task, org_doc_task, user_context_flag_task, return_exceptions=True,
    )
    org_info = enrich_chat_identity(
        user_info, org_id, user_doc, org_doc, user_context_flag, logger_,
    )

    entity_vector_store = await entity_vector_store_task

    client_name = request.headers.get("client-name")

    # `aclosing`: closing this generator (client gone, collector done) must close
    # the bridge now so its producer task is cancelled, not whenever it is GC'd.
    async with aclosing(run_chat_stream(
        query_dict, user_info, llm, policy, logger_,
        retrieval_service=retrieval_service, graph_provider=graph_provider,
        reranker_service=None, config_service=config_service,
        org_info=org_info,
        model_name=query_info.modelName, model_key=query_info.modelKey,
        is_multimodal_llm=is_multimodal_llm, context_length=context_length,
        configured_context_window=configured_window,
        llm_provider=model_config.get("provider") or "",
        system_prompts_config=system_prompts_config, protocol=protocol,
        client_name=client_name,
        cancellation_registry=cancellation_registry,
        entity_vector_store=entity_vector_store,
        chat_profile=turn_profile,
    )) as events:
        async for event in events:
            yield event


async def resolved_turn_or_401(
    request: Request, *, agent_id: str | None, conversation_id: str | None
) -> ResolvedTurn | None:
    """The turn Node resolved for this legacy chat request (`X-PipesHub-Resolved`), or None when it sent none
    and today's reads apply. A header that does not verify, or none while the policy store is `on`, is 401
    `RESOLVED_TURN_REFUSED` with its reason; the request is never served from the reads instead."""
    try:
        return await resolved_turn_for(request, agent_id=agent_id, conversation_id=conversation_id)
    except ResolvedTurnRefused as refused:
        raise HTTPException(status_code=refused.http_status, detail=refused.detail()) from None


def _invalid_parameters(e: Exception) -> HTTPException:
    """A 400 that names no field or value; the reason goes to the server log, without the values sent."""
    reason = e.errors(include_url=False, include_input=False) if isinstance(e, ValidationError) else type(e).__name__
    logger.warning("Invalid request parameters: %s", reason)
    return HTTPException(status_code=400, detail="Invalid request parameters")


async def _parse_chat_query(
    request: Request,
    cancellation_registry: RunCancellationRegistry,
    graph_provider: IGraphDBProvider,
    *,
    streaming: bool,
) -> tuple["ChatQuery", ResolvedTurn | None]:
    """Request prelude shared by `/chat` and `/chat/stream`: parse, validate,
    verify the turn Node resolved, reject a `runId` that is already running,
    and record the session."""
    query_info = await _parse_body(
        request, get_chat_extension().chat_query_model(ChatQuery), "Invalid request parameters",
    )

    resolved = await resolved_turn_or_401(request, agent_id=None, conversation_id=query_info.conversationId)

    # A real HTTP 409 is only possible HERE, before `StreamingResponse` is
    # returned — once the SSE generator below starts, Starlette has already
    # committed the response to 200. See `RunCancellationRegistry.is_active`.
    if query_info.runId and await cancellation_registry.is_active(query_info.runId):
        raise HTTPException(status_code=409, detail=f"runId '{query_info.runId}' is already active")

    _chat_user = getattr(request.state, "user", {}) or {}
    # The auth layer may still accept a session for a short while after the account is switched off.
    require_live_person(await get_user_or_503(graph_provider, _chat_user.get("userId"), org_id=bound_org_id()))
    _chat_email = _chat_user.get("email")
    _search_type = "web_search" if query_info.chatMode == "web_search" else "internal_search"
    platform_events.emit(
        "chat.session.started",
        org_id=_chat_user.get("orgId"),
        user_id=_chat_user.get("userId"),
        user_email=_chat_email,
        email_domain=domain_from_email(_chat_email),
        chat_mode=query_info.chatMode,
        search_type=_search_type,
        streaming=streaming,
    )
    return await measurement_frames_decided(request, query_info), resolved


async def measurement_frames_decided(request: Request, query_info: "ChatQuery") -> "ChatQuery":
    """The run's measurement frames carry per-call cache counts: only an admin or a service account keeps the flag.
    Decided before the response starts, while a token Node refuses can still be answered 401."""
    if query_info.includeRetrievalContext and not await may_receive_measurement_frames(request):
        return query_info.model_copy(update={"includeRetrievalContext": False})
    return query_info


@router.post(
    "/chat",
    dependencies=[
        Depends(require_scopes(OAuthScopes.CONVERSATION_CHAT)),
        Depends(require_identified_caller),
        Depends(guard_agent_route),
    ],
)
async def askAI(
    request: Request,
    retrieval_service: RetrievalService = Depends(get_retrieval_service),
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(get_config_service),
    cancellation_registry: RunCancellationRegistry = Depends(get_run_cancellation_registry),
) -> JSONResponse:
    """Non-streaming twin of `/chat/stream`: runs the same agent-loop stream
    and returns its final `completion_data` as JSON (see `stream_collector`).

    Called by Node's `POST /api/v1/conversations/create` and
    `POST /api/v1/conversations/:id/messages`.
    """
    query_info, resolved = await _parse_chat_query(request, cancellation_registry, graph_provider, streaming=False)
    await assert_identity_allowed(
        _chat_principal(request),
        Workload.CHAT,
        config_service=config_service,
        container=getattr(request.app, "container", None),
    )
    stream = with_resolved_stages(resolved, _generate_chat_stream_via_agent_loop(
        request=request,
        query_info=query_info,
        retrieval_service=retrieval_service,
        graph_provider=graph_provider,
        config_service=config_service,
        cancellation_registry=cancellation_registry,
        resolved=resolved,
    ))
    outcome = await collect_stream_outcome(
        stream, request.is_disconnected, keep_events=get_chat_extension().completion_events(),
    )
    return outcome.to_response()


@router.post(
    "/chat/stream",
    dependencies=[
        Depends(require_scopes(OAuthScopes.CONVERSATION_CHAT)),
        Depends(require_identified_caller),
        Depends(guard_agent_route),
    ],
)
async def askAIStream(
    request: Request,
    retrieval_service: RetrievalService = Depends(get_retrieval_service),
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(get_config_service),
    cancellation_registry: RunCancellationRegistry = Depends(get_run_cancellation_registry),
) -> StreamingResponse:
    """Perform semantic search across documents with streaming events and tool support.

    Every mode (`internal_search`, `web_search`, `agent`) routes through the
    agent loop (`app.agents.chat_modes.run_chat_stream`) — see that package
    for the mode → tool/prefetch behavior.
    """
    query_info, resolved = await _parse_chat_query(request, cancellation_registry, graph_provider, streaming=True)
    await assert_identity_allowed(
        _chat_principal(request),
        Workload.CHAT,
        config_service=config_service,
        container=getattr(request.app, "container", None),
    )

    stream = with_resolved_stages(resolved, _generate_chat_stream_via_agent_loop(
        request=request,
        query_info=query_info,
        retrieval_service=retrieval_service,
        graph_provider=graph_provider,
        config_service=config_service,
        cancellation_registry=cancellation_registry,
        resolved=resolved,
    ))

    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Cache-Control",
        },
    )


# Node's conversation routes (conversation:chat) and agent conversation routes
# (agent:execute) both forward here with the caller's token.
@router.post(
    "/chat/cancel",
    dependencies=[Depends(require_scopes(OAuthScopes.CONVERSATION_CHAT, OAuthScopes.AGENT_EXECUTE))],
)
async def cancel_chat_stream(
    request: Request,
    cancellation_registry: RunCancellationRegistry = Depends(get_run_cancellation_registry),
) -> dict[str, bool]:
    """Cooperatively cancel an in-flight run — one endpoint for both
    assistant (`/chat/stream`) and agent (`/{agent_id}/chat/stream`) runs,
    since the registry is keyed by `runId` alone. Node's own
    `/conversations/:id/cancel` and `/agents/:key/conversations/:id/cancel`
    routes (owner-filtered against Mongo) forward here after their own
    ownership check; this is the second, independent check against the
    `RunOwner` the run was actually registered with.

    Never a 4xx for "already finished"/"unknown" — `{cancelled: false}` —
    only for a genuine mismatch (403) or a malformed `runId` (400, via
    `CancelRunRequest`'s field validator).
    """
    cancel_request = await _parse_body(request, CancelRunRequest, "Invalid request parameters")

    user = getattr(request.state, "user", {}) or {}
    requester = CancelRequester(
        user_id=user.get("userId", ""),
        org_id=user.get("orgId", ""),
        conversation_id=cancel_request.conversationId,
    )

    outcome = await cancellation_registry.cancel(cancel_request.runId, requester)
    if outcome == "forbidden":
        raise HTTPException(status_code=403, detail="You do not own this run")
    return {"cancelled": outcome == "cancelled"}


@router.post(
    "/chat/steer",
    dependencies=[Depends(require_scopes(OAuthScopes.CONVERSATION_CHAT, OAuthScopes.AGENT_EXECUTE))],
)
async def steer_chat_stream(request: Request) -> dict[str, str]:
    """Hands a question to the run that is answering, for its loop to read before the next model call.

    `not_active` (never a 4xx) when the run is done, is on another worker, or has no inbox: the
    client keeps the question in its queue, which sends it after the answer. `full` likewise.
    """
    steer_request = await _parse_body(request, SteerRunRequest, "Invalid request parameters")
    user = getattr(request.state, "user", {}) or {}
    requester = RunOwner(
        user_id=user.get("userId", ""), org_id=user.get("orgId", ""), conversation_id=steer_request.conversationId,
    )
    outcome = STEER_REGISTRY.steer(
        steer_request.runId, requester, SteeredInput(id=steer_request.clientMessageId, text=steer_request.text),
    )
    if outcome == "forbidden":
        raise HTTPException(status_code=403, detail="You do not own this run")
    return {"status": outcome}
