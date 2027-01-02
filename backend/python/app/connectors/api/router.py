import asyncio
import base64
import contextlib
import copy
import hashlib
import io
import json
import logging
import mimetypes
import os
import re
import tempfile
import time
import weakref
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, cast
from urllib.parse import parse_qs, urlencode, urlparse
from uuid import uuid4

from dependency_injector.wiring import Provide, inject
from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, Response, StreamingResponse
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest, MediaIoBaseDownload
from pydantic import BaseModel
from starlette.background import BackgroundTask

from app import edition_services, platform_events
from app.agents.actions.knowledge_graph.catalog import ConnectorCatalog
from app.agents.actions.knowledge_graph.identifiers import _BARE_ISSUE_KEY, _is_url
from app.agents.actions.knowledge_graph.models import (
    NavigationView,
    NodeRow,
    PaginationInfo,
)
from app.agents.actions.knowledge_graph.navigator import (
    GraphNavigator,
    ListingFailedError,
)
from app.agents.actions.knowledge_graph.ops.time_range import (
    parse_time_range,
    time_range_to_kh_filters,
)
from app.agents.actions.knowledge_graph.resolver import RecordResolver
from app.agents.actions.knowledge_graph.views import (
    render_lookup_result,
    render_navigation_view,
)
from app.api.connection_limit import (
    connection_apps,
    connector_outside_connection,
    connector_page_inside_connection,
    connectors_inside_connection,
    hide_record_parents_outside_connection,
    hide_source_paths,
    ids_outside_connection,
    keep_connector_inside_connection,
    keep_path_inside_connection,
    named_inside_connection,
    refuse_any_connection_limit,
    refuse_new_source_with_connection_limit,
    refuse_outside_connection,
    root_lists_what_the_limit_names,
)
from app.api.middlewares.auth import (
    bind_reader_limit,
    connection_limit,
    is_request_admin,
    require_interactive_session,
    require_interactive_session_except,
    require_scopes,
    require_service_token,
)
from app.api.middlewares.request_log import (
    add_request_log_fields,
    bind_request_log_fields,
    mark_request_failure,
)
from app.api.middlewares.token_policy import has_service_scope
from app.api.record_parents import hide_record_parents_from_reader
from app.api.request_body import read_json_object, text_field
from app.api.scope_family import (
    KB,
    READ,
    REINDEX,
    app_family,
    ids_outside_family,
    origins_for_family,
    refuse_node_outside_family,
    refuse_uncovered_family,
)
from app.config import file_types
from app.config.configuration_service import (
    NO_CHANGE,
    ConfigConflict,
    ConfigSnapshot,
    ConfigStoreUnavailable,
    ConfigurationService,
    delete_config_confirmed,
    start_over_unless_readable,
    update_config_changed,
)
from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    AppStatus,
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
    sanitize_content_type,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import (
    DefaultEndpoints,
    OAuthScopes,
    TokenScopes,
    config_node_constants,
)
from app.config.redaction import REDACTED_PLACEHOLDER
from app.config.replace_unreadable import replacement_allowed
from app.connectors.api.connector_stats_cache import connector_stats
from app.connectors.api.linked_items import OpenIds, with_openable_links
from app.connectors.api.padded_stream import pad_while_built
from app.connectors.core.address_policy import public_only_for_scope
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectionCheckResult,
    ConnectorInitError,
    action_items_json,
    dispose_connector,
    init_connector,
)
from app.connectors.core.base.connector.instance_lock import (
    connector_init_lock,
    note_sign_in_change,
    sign_in_changes,
)
from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.base.data_processor.permission_sync_gate import (
    PERSONAL_CAP_CHECK_FAILED,
    PersonalConnectorCapReachedError,
    PersonalConnectorCapUnavailableError,
)
from app.connectors.core.base.error.stream_errors import (
    STREAM_PADDED_HEADER,
    connection_failure,
    internal_service_status,
    not_downloadable,
    outage_status_for,
    to_internal_service_error,
    to_stream_error,
)
from app.connectors.core.base.token_service.oauth_service import (
    OAuthProvider,
    OAuthStateError,
    OAuthStoreUnavailableError,
    OAuthToken,
    read_oauth_config,
)
from app.connectors.core.base.user_access import (
    forget_workspace_name,
    save_workspace_name,
)
from app.connectors.core.base.version_time import note_version_time_demand
from app.connectors.core.constants import (
    AuthFieldKeys,
    ConnectorErrorCodes,
    ConnectorRegistryAuthMetadataKeys,
    ConnectorRequestKeys,
    ConnectorStateKeys,
    OAuthConfigKeys,
)
from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.registry.auth_builder import AuthType
from app.connectors.core.registry.code_indexing_flags import (
    code_filters_need_full_sync,
    exclude_path_problems,
    indexing_filters_changed,
    sync_filters_changed_beyond_branch,
)
from app.connectors.core.registry.code_repo_entries import (
    entries_awaiting_lookup,
    entries_nested,
    entry_problems,
)
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.connectors.core.registry.connector_registry import (
    ConnectorInstanceNotDeletedError,
    ConnectorRegistry,
)
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterOptionsResponse,
    FilterSettingsUnavailableError,
    SyncFilterKey,
    sync_filter_operator_problems,
    sync_filter_selection_problems,
    unreadable_sync_filter_problems,
)
from app.connectors.core.registry.folder_scope import (
    folder_path_problems,
    saved_folder_values,
)
from app.connectors.core.registry.strict_filter_rows import (
    CODE_ENTRY_ROWS,
    STRICT_FILTER_CONNECTORS,
    refusal_of,
)
from app.connectors.core.registry.sync_field_validation import (
    sync_custom_field_problems,
)
from app.connectors.core.sync.progress_view import build_progress_view
from app.connectors.core.sync.sync_coordinator import (
    connector_processes,
    get_coordinator,
    run_left_by_this_pod,
)
from app.connectors.core.sync.sync_dispatcher import get_dispatcher
from app.connectors.core.sync.sync_runner import (
    STALE_SYNC_REPAIR_INTERVAL_SEC,
    SYNC_STOP_REQUESTED_FOR,
    record_stop,
    repair_stale_sync,
    run_looks_dead,
    stale_sync_after_ms,
    stop_was_requested,
    write_app_status,
)
from app.connectors.services.access_mode_change import (
    ACCESS_MODE_WORKSPACE,
    keep_access_mode,
    new_connector_mode,
    opened_to_workspace,
    show_unstated_mode,
    tell_of_workspace_access,
)
from app.connectors.services.connector_delete_request import (
    REQUEST_WAIT_SECONDS,
    ConnectorBusyError,
    ConnectorLeftMarkedError,
    request_connector_delete,
)
from app.connectors.services.event_service import evict_cached_connector
from app.connectors.services.kafka_service import KafkaService
from app.connectors.services.owed_files import save_then_send
from app.connectors.services.reindex_events import build_reindex_event
from app.connectors.services.removal_notice import removal_audience, tell_of_removal
from app.connectors.services.storage_release import read_pending_storage_release
from app.connectors.services.toggle_notice import tell_owner_of_toggle
from app.connectors.services.vector_cleanup_events import (
    build_stored_document_cleanup_events,
)
from app.connectors.services.vector_store_rebuild import (
    VectorStoreRebuildBusyError,
    VectorStoreRebuildConflictError,
    acquire_rebuild_lock,
    assert_no_indexing_in_flight,
    list_rebuild_apps,
    precision_wait_in_force,
    release_rebuild_lock,
    schedule_vector_store_job_async,
    start_vector_store_cleanup,
    start_vector_store_reindex,
)
from app.connectors.sources.atlassian.core.auth_fields import (
    apply_confluence_jira_scope,
)
from app.connectors.sources.custom_source import contract, credentials
from app.connectors.sources.custom_source.entrance import refuse as refuse_push
from app.connectors.sources.custom_source.entrance import refuse_where_not_offered
from app.connectors.sources.custom_source.model import PUSH_MODE, is_custom_source
from app.connectors.sources.custom_source.upload_storage import (
    CANNOT_STORE_MESSAGE,
    UploadStorage,
)
from app.core import org_context
from app.core.org_context import bound_org_id, current_org_id, org_of, system
from app.core.org_jobs import for_each_org, of_org
from app.core.signed_url import SIGNED_URL_PURPOSE, SignedUrlHandler
from app.edition_config import (
    allowed_connector_list_scopes,
    annotate_oauth_inheritance,
    authorize_connector_stats,
    build_graph_data_store,
    can_reveal_secrets,
    default_connector_scope,
    ensure_oauth_default,
    forbid_inherited_oauth_mutation,
    mask_oauth_config_for_response,
    oauth_create_extra_fields,
    prepare_oauth_app_delete,
    resolve_config_service,
    resolve_job_config_service,
    resolve_oauth_config,
    resolve_oauth_configs,
    resolve_shared_oauth_config_for_flow,
    schedule_token_refresh_kwargs,
    strip_redacted_fields,
    vector_store_rebuild_available,
)
from app.edition_containers import ConnectorAppContainer
from app.edition_services import (
    get_data_entities_processor_cls,
    max_connector_workers,
    sync_executor_enabled,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.harness.knowledge.service import KnowledgePublications
from app.models.entities import (
    ArtifactRecord,
    LifecycleStatus,
    Record,
    RecordType,
    answered_link,
    deserialize_artifact_versions,
    learn_app_types,
)
from app.modules.authz.chat_content_access import (
    SERVED_VERSION,
    can_read_record,
    is_chat_content,
    resolve_read_access,
    served_version,
)
from app.modules.demo_data.access import refuse_hidden_demo_record
from app.modules.indexing import refresh_intent
from app.modules.ocr import viewing as ocr_viewing
from app.modules.pipeline.models import RETRYABLE_STAGES
from app.modules.pipeline.parse_now import ParseNow, optional_redis
from app.modules.pipeline.state import stage_summaries
from app.services.cache.invalidation_hooks import (
    notify_connector_permissions_changed,
    notify_kb_records_changed,
)
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import (
    is_custom_sources_enabled,
    read_platform_feature_flag,
)
from app.services.graph_db.common.app_visibility import (
    ADMIN_OFF_AT,
    CONFIG_SAVE_OFF_AT,
    CREDENTIALS_REVOKED_AT,
    RECORDS_WHEN_OFF,
    RECORDS_WHEN_OFF_VALUES,
    records_when_off,
)
from app.services.graph_db.common.utils import (
    NOBODYS_ORG,
    run_org_from_app_edge,
    shown_api_record,
)
from app.services.graph_db.conditions import EQ, IS_NULL, IS_TRUE, NOT_TRUE, Cond
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.messaging import record_titles
from app.services.messaging.config import Topic
from app.services.messaging.record_titles import build_record_title_message
from app.services.permissions import access_status
from app.services.permissions.currency import chosen_mode, switch_fields
from app.services.permissions.mode import AclFilterMode
from app.services.permissions.structure_generation import (
    note_structure_change,
    store_now,
)
from app.services.rate_budget import account_scope
from app.services.storage_documents import (
    BoundReadChanged,
    BoundReadOutOfRange,
    StorageDocumentInfo,
    StorageDocuments,
    StorageUploadError,
)
from app.services.vector_db.rebuild_state import PHASE_DROPPING, get_cleanup_phase
from app.sources.client.http.address_guard import (
    AddressNotAllowedError,
    check_url_allowed,
)
from app.utils.api_call import (
    ResponseTooLargeError,
    make_api_call,
    relay_stored_file,
    spooled_response,
)
from app.utils.byte_range import ByteRange, resolve_range
from app.utils.chat_helpers import (
    accessible_node_ids,
    keep_context_blocks_inside_connection,
    keep_row_summaries_inside_connection,
    record_to_text,
)
from app.utils.content_tag import (
    SERVED_VERSION_TIMEOUT_SECONDS,
    content_tag,
    if_none_match_matches,
    preview_pdf_pipeline,
)
from app.utils.credential_refresh_log import token_endpoint_error_class
from app.utils.desktop_state import mark_desktop_state, strip_desktop_state
from app.utils.egress_ips import get_egress_ips
from app.utils.email_domain import domain_from_email
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.env_config import env_int
from app.utils.error_class import log_failure
from app.utils.fetch_full_record import _fetch_multiple_records_impl
from app.utils.filename_utils import upload_extension
from app.utils.http_client_events import aiohttp_tracing
from app.utils.jwt import generate_jwt
from app.utils.logger import create_logger
from app.utils.logging_fields import log_event, log_once
from app.utils.not_indexed import not_indexed_note
from app.utils.oauth_config import (
    CREDENTIAL_REENTRY_MESSAGE,
    OAUTH_APP_OWNER_FIELD,
    OAUTH_DESTINATION_KEYS,
    SALESFORCE_INSTANCE_URL_ERROR,
    SALESFORCE_LOGIN_URL_ERROR,
    check_oauth_url_settings,
    check_salesforce_login_url_setting,
    extract_oauth_error_message,
    get_oauth_config,
    kept_secret_follows_new_address,
    oauth_app_owner,
    oauth_app_usable_by,
    pin_oauth_urls,
    reuses_secret_for_new_destination,
    validate_oauth_destinations,
)
from app.utils.oauth_errors import authorization_error_class, authorization_error_code
from app.utils.oauth_redirect import resolve_oauth_base_url
from app.utils.pdf_stream_conversion import (
    CONVERSION_FAILED,
    libreoffice_to_pdf,
    safe_conversion_input,
)
from app.utils.render_budget import FETCH_MAX_CHARS
from app.utils.request_context import current_request_id
from app.utils.request_deadline import PersonWaiting, person_waits
from app.utils.retry import retry_async
from app.utils.spool import SpoolFull, SpoolHandle
from app.utils.store_deadline import limit_statements_from_here, store_deadline
from app.utils.streaming import create_stream_record_response, start_streaming_response
from app.utils.temp_sweep import CONVERSION_PREFIX, owned_mkdtemp, remove_owned
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.untrusted_content import untrusted_content_headers
from app.utils.user_lookup import (
    await_or_503,
    check_agent_permission_or_503,
    check_record_access_or_503,
    get_document_or_503,
    get_org_or_503,
    get_record_or_503,
    get_user_or_503,
    raise_if_unavailable,
    read_or_503,
    refuse_failed_record_read,
)
from app.utils.user_messages import (
    DATABASE_UNREACHABLE,
    EPUB_PREVIEW_UNAVAILABLE,
    FILE_PREVIEW_UNAVAILABLE,
    action_failed,
    not_found,
    provider_failure,
)
from harness_core.knowledge.errors import PublicationAnswerOnly
from harness_core.knowledge.publications import require_raw

logger = create_logger("connector_service")

# The registry raises plain ValueErrors on the create path, some of which it wrote
# for the person setting the connector up. Their text names internals, so each one
# is answered with the same advice in our own words; anything else is a generic
# "check the settings".
NAME_TAKEN = "That name is already used by another connector. Pick a different name."


def _setup_failure_message(exc: ValueError) -> str:
    if isinstance(exc, PersonalConnectorCapReachedError):
        return str(exc)
    text = str(exc)
    if "already exists" in text:
        return NAME_TAKEN
    if "selected_auth_type is required" in text:
        return "Choose how this connector signs in, then try again."
    if "is not supported for connector" in text:
        return "That sign-in method isn't supported for this connector. Pick one of the options offered, then try again."
    return "We couldn't set up this connector with those details. Check the settings and try again."


router = APIRouter()

# What a token may send when it changes or creates a connector: names, sync and filter
# settings, and which sign-in form the connector uses. Everything else the handlers read
# (``auth``, ``baseUrl``, ``oauthConfigId``, and any key added later) holds a credential, links
# an OAuth app or names the host credentials are sent to, so it takes an interactive session.
# Allowed keys, and why each is safe:
#   sync, filters: schedules and what to index; neither holds a credential or a host.
#   connectorType, instanceName, scope: which connector, what to call it, who owns it.
#   authType: picks the sign-in form; the credentials for it are in ``auth``, which is refused.
#   connectorId: which saved connector the connection check reads stored settings from.
#   config (create): only its ``sync`` and ``filters``; ``config.auth`` is refused.
_CONNECTOR_UPDATE_ALLOWED: dict[str, Any] = {"sync": True, "filters": True}
_CONNECTOR_AUTH_UPDATE_ALLOWED: dict[str, Any] = {}
_CONNECTOR_CREATE_ALLOWED: dict[str, Any] = {
    "connectorType": True, "instanceName": True, "scope": True, "authType": True, "config": ["sync", "filters"],
}
_CONNECTOR_TEST_ALLOWED: dict[str, Any] = {"authType": True, "connectorId": True}
# An off-list key is refused whenever it is present, even empty, because an empty ``auth`` on a
# save route clears what is stored. These are the empty ones a real caller sends and that store
# nothing: the SDK connection-check examples send ``auth: {}``, and mcp-server ``add_web_source``
# and the SDK create examples send ``config: {auth: {}}``.
_EMPTY_AUTH_OK = ("auth",)
_EMPTY_CONFIG_AUTH_OK = ("config.auth",)


async def _require_vector_store_rebuild_enabled(request: Request) -> None:
    """FastAPI dependency — rejects with 403 when vector-store rebuild is
    unavailable. Applied to the cleanup and reindex endpoints."""
    if not vector_store_rebuild_available:
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail="Vector store rebuild is not available in this edition.",
        )
    container = getattr(request.app, "container", None)
    config_service = container.config_service() if container else None
    if config_service and not await read_platform_feature_flag(CONFIG.ENABLE_VECTOR_STORE_REBUILD, config_service):
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail="Vector store rebuild is disabled by the administrator.",
        )


OAUTH_INSTANCE_NAME = "oauthInstanceName"

# Mirrors the cap the agent's knowledgegraph__lookup_record tool applies.
MAX_LOOKUP_IDENTIFIERS = 10

def get_mime_type_from_record(record: Record) -> str:
    """
    Get the MIME type for a record, using the following priority:
    1. Record's stored mime_type attribute
    2. Guess from record_name or name extension using mimetypes module
    3. Fallback to application/octet-stream

    Args:
        record: The record object
    Returns:
        str: The MIME type
    """
    # Try to get mime_type from record
    stored = sanitize_content_type(getattr(record, 'mime_type', None))
    if stored:
        return stored

    # Try to guess from record_name or name attribute
    record_name = getattr(record, 'record_name', None) or getattr(record, 'name', None)
    if record_name:
        guessed_type, _ = mimetypes.guess_type(record_name)
        if guessed_type:
            return guessed_type

    # Fallback to octet-stream
    return "application/octet-stream"


# File types that require conversion to PDF for streaming
_PDF_CONVERTIBLE_EXTENSIONS: frozenset[str] = frozenset({"doc", "ppt", "pptx", "epub"})
_PDF_CONVERTIBLE_MIME_TYPES: frozenset[str] = frozenset({
    MimeTypes.DOC.value,
    MimeTypes.PPT.value,
    MimeTypes.PPTX.value,
    MimeTypes.GOOGLE_SLIDES.value,
    MimeTypes.EPUB.value,
})


def get_pdf_conversion_info(
    record: Record, mime_type: str | None = None
) -> tuple[bool, str, str | None]:
    """
    Determine whether a record should be converted to PDF (e.g., PPT/PPTX/Google
    Slides) and return the record's display name and file extension.

    Args:
        record: The record object
        mime_type: Optional pre-resolved MIME type. If not provided, it will be
            resolved via ``get_mime_type_from_record``.

    Returns:
        tuple of (needs_conversion, record_name, file_extension)
    """
    record_name = (
        getattr(record, "record_name", None)
        or getattr(record, "name", None)
        or "file"
    )

    file_extension: str | None = None
    if record_name and "." in record_name:
        file_extension = record_name.rsplit(".", 1)[-1].lower()

    resolved_mime = mime_type if mime_type else get_mime_type_from_record(record)
    if file_extension not in _PDF_CONVERTIBLE_EXTENSIONS:
        if resolved_mime == MimeTypes.DOC.value:
            file_extension = "doc"
        elif resolved_mime == MimeTypes.PPT.value:
            file_extension = "ppt"
        elif resolved_mime in {MimeTypes.PPTX.value, MimeTypes.GOOGLE_SLIDES.value}:
            # Google Slides exports are returned as OOXML presentations by the
            # connector, so LibreOffice needs a .pptx suffix to detect them.
            file_extension = "pptx"
        elif resolved_mime == MimeTypes.EPUB.value:
            file_extension = "epub"
    needs_conversion = (
        file_extension in _PDF_CONVERTIBLE_EXTENSIONS
        or resolved_mime in _PDF_CONVERTIBLE_MIME_TYPES
    ) and not _is_pushed(record)

    return needs_conversion, record_name, file_extension


def _is_pushed(record: Record) -> bool:
    """A custom source's record: its bytes and its title are whatever a client sent, so LibreOffice never opens it."""
    return getattr(record, "connector_name", None) == Connectors.CUSTOM_SOURCE


def _refuse_pushed_pdf_preview(record: Record) -> None:
    """Where a pushed record would have been converted, answer as a failed conversion: the app then shows the file as it
    is, or offers its download. A stored PDF is served as it is, whatever its title says."""
    if not _is_pushed(record):
        return
    mime = get_mime_type_from_record(record)
    title = Path(getattr(record, "record_name", None) or "").suffix.lower().lstrip(".")
    if mime != MimeTypes.PDF.value and (title in _PDF_CONVERTIBLE_EXTENSIONS or mime in _PDF_CONVERTIBLE_MIME_TYPES):
        raise HTTPException(
            status_code=HttpStatusCode.UNPROCESSABLE_ENTITY.value,
            detail={"reasonCode": CONVERSION_FAILED, "message": FILE_PREVIEW_UNAVAILABLE},
        )


def _refuse_epub_pdf_preview(file_extension: str | None) -> None:
    if (file_extension or "").lower().lstrip(".") == "epub":
        # LibreOffice can write EPUB but has no filter to open it.
        raise HTTPException(
            status_code=HttpStatusCode.UNPROCESSABLE_ENTITY.value,
            detail=EPUB_PREVIEW_UNAVAILABLE,
        )


# What a record says of the artifact itself, whichever version is read. Any other field describes the newest version, a
# field added later included, so an older version is answered without it.
_SAME_FOR_EVERY_VERSION = (
    "id", "_key", "orgId", "recordName", "recordType", "externalRecordId", "connectorId", "connectorName", "origin",
    "createdAtTimestamp", "sourceCreatedAtTimestamp", "isDeleted", "isArchived", "webUrl", "hideWeburl",
    "previewRenderable", "accessRule", "externalGroupId", "externalParentId", "recordGroupId", "rootRecordGroupId",
    "parentNodeId",
)


async def _record_as_of(graph_provider: IGraphDBProvider, record: dict, version: int) -> dict:
    """An artifact's record as of `version`: what a reader who may open no later version is told of it."""
    if version == (record.get("version") or 1):
        return record
    record_id = record.get("id") or record.get("_key")
    artifact = await graph_provider.get_document(record_id, CollectionNames.ARTIFACTS.value) if record_id else None
    entry = next(
        (e for e in deserialize_artifact_versions((artifact or {}).get("versions")) if e.get("registryVersion") == version),
        {},
    )
    changed = entry.get("createdAt") or record.get("createdAtTimestamp")
    return {
        **{key: record[key] for key in _SAME_FOR_EVERY_VERSION if key in record},
        "version": version,
        "sizeInBytes": entry.get("sizeBytes"),
        "mimeType": entry.get("mimeType"),
        "updatedAtTimestamp": changed,
        "sourceLastModifiedTimestamp": changed,
        # Artifacts are not indexed.
        "indexingStatus": ProgressStatus.NOT_STARTED.value,
        "extractionStatus": ProgressStatus.NOT_STARTED.value,
    }


async def _recover_artifact_version(
    record: Record,
    org_id: str,
    config_service: ConfigurationService,
    graph_provider: IGraphDBProvider | None,
    record_version: int,
    version: int,
) -> int | None:
    """Best-effort mapping for an artifact whose `versions` bookkeeping was
    lost — see `versioning.recover_and_persist_version_mapping`. Returns
    None (caller 404s) when the storage history cannot verify the layout."""
    if graph_provider is None:
        return None
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.artifact_registry.versioning import (
        recover_and_persist_version_mapping,
    )

    return await recover_and_persist_version_mapping(
        graph_provider=graph_provider,
        blob_store=BlobStorage(logger, config_service),
        artifact_id=record.id,
        org_id=org_id,
        document_id=record.external_record_id,
        current_version=record_version,
        version=version,
    )


async def _stream_artifact_from_storage(
    record: Record,
    org_id: str,
    config_service: ConfigurationService,
    convert_to: str | None = None,
    version: int | None = None,
    graph_provider: IGraphDBProvider | None = None,
) -> Response | StreamingResponse:
    """Fetch an ARTIFACT record's content from blob storage and return it.

    Uses the same storage buffer API as the KB connector, keyed on
    ``record.external_record_id`` (which holds the blob storage document ID).

    When ``convert_to == MimeTypes.PDF.value`` and the artifact is a PPT/PPTX
    (or Google Slides) file, the buffer is converted to PDF via LibreOffice
    before being returned — mirroring the behaviour of the non-artifact
    streaming path so the frontend PDF renderer can preview it.

    ``version`` is a REGISTRY version number (what the frontend/marker
    knows about), mapped to the storage layer's ``versionHistory`` index via
    ``resolve_storage_version`` — the SAME mapping decision
    ``ArtifactRegistryService._resolve_storage_version`` uses, not
    reimplemented here. ``record`` (an ``ArtifactRecord`` from
    ``get_record_by_id``) already carries both ``.version`` and
    ``.versions`` from the merged records+artifacts graph docs, so no extra
    graph fetch is needed.
    """
    external_id = record.external_record_id
    if not external_id:
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value,
            detail="Artifact record has no storage document ID",
        )

    storage_version: int | None = None
    if version is not None:
        from app.services.artifact_registry.versioning import (
            VersionMappingNotFoundError,
            resolve_storage_version,
        )

        record_version = getattr(record, "version", 1)
        record_versions = getattr(record, "versions", []) or []
        logger.debug(
            "Version-pinned stream: requested_version=%s record_version=%s "
            "versions_count=%d versions=%r",
            version, record_version, len(record_versions), record_versions,
        )
        try:
            storage_version = resolve_storage_version(
                record_version, record_versions, version,
            )
        except VersionMappingNotFoundError as e:
            # A card already on screen pinning an older version must not go
            # dead just because a later bump lost its graph write — recover
            # the mapping from the storage history when its length proves
            # the layout, and repair the graph while we are here.
            storage_version = await _recover_artifact_version(
                record, org_id, config_service, graph_provider, record_version, version,
            )
            if storage_version is None:
                raise HTTPException(
                    status_code=HttpStatusCode.NOT_FOUND.value,
                    detail=not_found("This version of the file"),
                ) from e
        logger.debug(
            "Version-pinned stream: resolved storage_version=%s for registry version=%s",
            storage_version, version,
        )
    of_version = version is not None and record.record_type == RecordType.ARTIFACT

    endpoints = await config_service.get_config(
        config_node_constants.ENDPOINTS.value
    )
    storage_url = endpoints.get("storage", {}).get(
        "endpoint", DefaultEndpoints.STORAGE_ENDPOINT.value
    )

    buffer_url = f"{storage_url}/api/v1/document/internal/{external_id}/buffer"

    held: list[SpoolHandle] = []

    async def read(index: int | None) -> bytes | SpoolHandle:
        response = await make_api_call(
            route=buffer_url if index is None else f"{buffer_url}?version={index}", token=storage_token,
            max_bytes=_relay_cap(record), spool_body=not needs_conversion,
        )
        data = response["data"]
        if isinstance(data, SpoolHandle):
            held.append(data)
            return data
        if isinstance(data, dict):
            data = data.get("data")
        return (bytes(data) if isinstance(data, list) else data) or b""

    async def history() -> list[dict]:
        from app.modules.transformers.blob_storage import BlobStorage

        return await BlobStorage(logger, config_service).get_document_version_history(org_id, external_id)

    jwt_payload = {
        "orgId": org_id,
        "scopes": ["storage:token"],
    }
    storage_token = await generate_jwt(config_service, jwt_payload)

    mime = record.mime_type if record.mime_type else "application/octet-stream"

    needs_conversion = False
    if convert_to == MimeTypes.PDF.value:
        needs_conversion, record_name, file_extension = get_pdf_conversion_info(
            record, mime_type=mime
        )

    # A version of a chat file is known only from its bytes: all are read, a large file's to disk, and compared before
    # any is given.
    if not needs_conversion and not of_version:
        # The file goes through in chunks: this process never holds it whole.
        try:
            return await relay_stored_file(
                buffer_url if storage_version is None else f"{buffer_url}?version={storage_version}", storage_token,
                media_type=mime,
                headers=untrusted_content_headers(mime), max_bytes=_relay_cap(record),
            )
        except Exception as e:
            err = _relay_failure(e)
            _log_by_answer(err, "Failed to fetch artifact buffer for record %s: %s", record.id, str(e))
            raise err from e

    from app.services.artifact_registry.versioning import (
        VersionNotStoredError,
        read_version,
    )

    try:
        buffer = await read(storage_version) if not of_version else await read_version(
            version=version, current_version=getattr(record, "version", None) or 1, index=storage_version,
            versions=getattr(record, "versions", None),
            content_hash=getattr(record, "content_hash", None), read=read, history=history,
        )
        if isinstance(buffer, SpoolHandle):
            answer = spooled_response(buffer, media_type=mime, headers=untrusted_content_headers(mime))
            held.remove(buffer)
            return answer
    except VersionNotStoredError as e:
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This version of the file"),
        ) from e
    except Exception as e:
        # make_api_call raises ApiCallError carrying the storage service's own
        # status; without this it falls through to a blanket 500.
        err = _relay_failure(e)
        _log_by_answer(err, "Failed to fetch artifact buffer for record %s: %s", record.id, str(e))
        raise err from e
    finally:
        for handle in held:
            handle.release()

    if not needs_conversion:
        return Response(content=buffer, media_type=mime, headers=untrusted_content_headers(mime))

    try:
        return await convert_buffer_to_pdf_stream(
            buffer, record_name, file_extension
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error converting artifact to PDF: {str(e)}", exc_info=True
        )
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to convert artifact to PDF",
        ) from e


def _log_by_answer(err: HTTPException, msg: str, *args: object) -> None:
    """Log a failure at the level of the answer it becomes. Call inside ``except``: a 5xx is ours and keeps its traceback;
    a 4xx (the source refused, the file is too large, reconnect needed) is not ours to fix and must not alert."""
    if err.status_code >= HttpStatusCode.INTERNAL_SERVER_ERROR.value:
        logger.error(msg, *args, exc_info=True)
    else:
        logger.warning(msg, *args)


def _relay_failure(exc: BaseException) -> HTTPException:
    """The answer for a stored file that could not be relayed: 413 for a capped type over its limit, else the usual mapping."""
    if isinstance(exc, ResponseTooLargeError):
        return HTTPException(
            status_code=HttpStatusCode.PAYLOAD_TOO_LARGE.value,
            detail="This file is larger than the size limit for its type.",
        )
    if isinstance(exc, SpoolFull):
        return HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=action_failed("open this file"), headers={"Retry-After": "30"},
        )
    return to_internal_service_error(exc)


def _relay_cap(record: Record) -> int | None:
    """The size a capped text type (.log, .cfg) is held to, else None: checked against Content-Length before relaying."""
    name = getattr(record, "record_name", None) or ""
    extension = name.rsplit(".", 1)[-1] if "." in name else None
    return file_types.TEXT_LOG_HARD_LIMIT_BYTES if file_types.is_bounded_text(extension) else None


async def get_graph_provider(request: Request) -> IGraphDBProvider:
    """Return graph DB provider from app state (set at startup)."""
    return request.app.state.graph_provider


async def get_kafka_service(request: Request) -> KafkaService:
    container: ConnectorAppContainer = request.app.container
    return container.kafka_service()


async def _invoke_connector_stream(
    connector_obj: BaseConnector,
    record: Record,
    user_id: str | None = None,
) -> Response | StreamingResponse | None:
    """Call the connector's stream_record and resolve the source call eagerly.

    Mapping happens here so every source failure — whether raised while
    building the response or on the stream's first chunk — becomes a real
    status before Starlette commits one.
    """
    # Same source the connectors use, so a failure names one connector
    # regardless of whether it surfaced here or inside stream_record.
    connector_display = connector_obj.display_name
    try:
        app_name = connector_obj.get_app_name()
        if app_name in (
            Connectors.GOOGLE_DRIVE_WORKSPACE,
            Connectors.GOOGLE_MAIL_WORKSPACE,
        ):
            buffer = await connector_obj.stream_record(record, user_id)
        else:
            buffer = await connector_obj.stream_record(record)

        if isinstance(buffer, StreamingResponse):
            buffer = await start_streaming_response(buffer)
        return buffer
    except HTTPException:
        raise
    except Exception as e:
        err = to_stream_error(e, connector=connector_display)
        _log_by_answer(err, "Error streaming record %s from %s: %s", record.id, connector_display, str(e))
        raise err from e


async def _unpadded_connector_stream(
    connector_obj: BaseConnector, record: Record, user_id: str | None,
) -> Response | StreamingResponse | None:
    response = await _invoke_connector_stream(connector_obj, record, user_id)
    if isinstance(response, Response):  # only pad_while_built may say a body is padded
        del response.headers[STREAM_PADDED_HEADER]
    return response


_NOT_MODIFIED = 304


def _refuse_placeholder_content(record: Record) -> None:
    """A placeholder is a navigation stub with no content of its own."""
    if getattr(record, "is_placeholder", False) is True:
        raise not_downloadable(
            "This item is a placeholder and has no content to open.",
            connector=getattr(record.connector_name, "value", None),
        )


def refuse_connector_state(connector_instance: dict[str, Any] | None, *, loaded: bool = False) -> None:
    """Refuse a record whose connector is gone (404) or disabled (409).

    The stream route runs this when the connector is not in memory (``loaded`` False); a loaded
    connector is served as it always was. The details call of a content open runs it for every
    connector record whether the connector is loaded or not, so an open the stream would refuse is
    refused there first.

    A custom source is different while paused: pausing stops pushes only, and its content is our own stored copy. It is
    closed while being removed, loaded or not, and a paused one whose access is still being checked stays refused.
    """
    if not connector_instance:
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value,
            detail="The connector for this record no longer exists or was deleted. The record cannot be streamed.",
        )
    pushed = is_custom_source(connector_instance)
    if pushed:
        _check_connector_not_deleting(connector_instance)
    if loaded:
        return
    name = connector_instance.get("name", "connector")
    paused_reads = pushed and not connector_instance.get("accessCheckPending")
    if not connector_instance.get("isActive", False) and not paused_reads:
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            detail=f"The connector '{name}' is currently disabled. Enable it from Connector Settings and try again.",
        )
    if not connector_instance.get("type", ""):
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value,
            detail="The connector for this record no longer exists or was deleted. The record cannot be streamed.",
        )


def _version_to_serve(record: Record, asked: int | None) -> int | None:
    """The version of an artifact the check is made for and the content is read by: the current one of `record` when none
    was asked."""
    if asked is None and record.record_type == RecordType.ARTIFACT:
        return getattr(record, "version", None) or 1
    return asked


async def _resolve_record_content_response(
    *,
    record: Record,
    org_id: str,
    user_id: str,
    is_admin: bool,
    convert_to: str | None,
    version: int | None,
    request: Request,
    config_service: ConfigurationService,
    graph_provider: IGraphDBProvider,
    emit_validators: bool = False,
    if_none_match: str | None = None,
    range_header: str | None = None,
    if_range: str | None = None,
    text_layer: bool = False,
    every_link: bool = False,
) -> Response | StreamingResponse:
    """Shared dispatch: UPLOAD/ARTIFACT/ATTACHMENTS → blob storage;
    CONNECTOR → lazy-init connector + stream_record.

    Used by `stream_record`, `stream_record_internal`, `download_file`, and the
    new agent-facing internal content endpoint, so the routing decision lives
    in exactly one place.

    The blocks of a connector record name the records linked to it: only those
    ``user_id`` can open, unless ``every_link`` (the indexing service).
    """
    _refuse_placeholder_content(record)

    if convert_to == MimeTypes.PDF.value:
        # Before fetching, so a failed fetch cannot hide why there is no preview.
        if not (_is_pushed(record) and get_mime_type_from_record(record) == MimeTypes.PDF.value):
            _refuse_epub_pdf_preview(get_pdf_conversion_info(record)[2])
        _refuse_pushed_pdf_preview(record)

    if record.record_type == RecordType.ARTIFACT or record.connector_name in (
        Connectors.ATTACHMENTS, Connectors.CODING_SANDBOX,
    ):
        return await _stream_artifact_from_storage(
            record, org_id, config_service, convert_to=convert_to, version=version,
            graph_provider=graph_provider,
        )

    connector_id = record.connector_id
    connector_instance = await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value)
    refuse_connector_state(connector_instance, loaded=True)

    container: ConnectorAppContainer = request.app.container
    connector_registry: ConnectorRegistry = request.app.state.connector_registry

    connector_obj = await _get_streaming_connector(
        container=container,
        connector_id=connector_id,
        connector_instance=connector_instance,
        connector_registry=connector_registry,
        graph_provider=graph_provider,
        user_id=user_id,
        org_id=org_id,
        is_admin=is_admin,
        logger=logger,
    )

    open_ids = None if every_link else _openable_by_caller(request, graph_provider, user_id, org_id)

    if text_layer and convert_to is None and not _over_layer_cap(record):
        named = await ocr_viewing.layer_name(
            graph_provider, config_service, logger, org_id=org_id, record_id=record.id,
        )
        if named is not None and not ocr_viewing.LAYERED_OPENS.locked():
            await ocr_viewing.LAYERED_OPENS.acquire()
            try:
                served = await _serve_text_layer(
                    connector_obj, record, user_id, org_id, config_service, named, emit_validators=emit_validators,
                    open_ids=open_ids,
                )
            except BaseException:
                ocr_viewing.LAYERED_OPENS.release()
                raise
            # The response holds the layer, or the original it replays: the permit goes with it until it is sent.
            return _released_when_sent(served, ocr_viewing.LAYERED_OPENS.release)
        if named is not None and log_once("connectors.stream.layer_busy"):
            logger.info("ocr.layer_busy record_id=%s max_concurrent=%d", record.id, ocr_viewing.MAX_LAYERED_OPENS)

    if not emit_validators:
        return await _serve_record_bytes(connector_obj, record, user_id, convert_to, open_ids=open_ids)

    # The validator is read where a 200 would start its byte read, after every refusal above, so a 304
    # is only ever an answer to a caller who could have had the bytes.
    wants_pdf = convert_to == MimeTypes.PDF.value and get_pdf_conversion_info(record)[0]
    variant: Literal["original", "pdf"] = "pdf" if wants_pdf else "original"
    pipeline = await asyncio.to_thread(preview_pdf_pipeline) if variant == "pdf" else None
    info1 = await _served_info(connector_obj, record)
    etag = content_tag(record.id, info1, variant, pipeline=pipeline)
    # Bound reads (whole or partial) need the original bytes of a stored object whose size and version were verified.
    bound = (
        variant == "original"
        and etag is not None
        and info1 is not None
        and info1.object_size is not None
        and callable(getattr(connector_obj, "stream_record_bound", None))
    )
    if if_none_match_matches(if_none_match, etag):
        return Response(status_code=_NOT_MODIFIED, headers=_validator_headers(etag, ranges=bound))

    if bound:
        # A Range is honoured only against the representation the caller holds: an If-Range that is not the
        # current strong tag (RFC 9110 section 13.1.5) gets the whole body.
        wanted = range_header if if_range is None or if_range.strip() == etag else None
        plan = resolve_range(wanted, info1.object_size)
        if plan == "unsatisfiable":
            raise HTTPException(
                status_code=HttpStatusCode.RANGE_NOT_SATISFIABLE.value,
                detail="Requested range not satisfiable",
                headers={"Content-Range": f"bytes */{info1.object_size}"},
            )
        streamed = await _serve_bound(connector_obj, record, info1, etag, plan)
        if streamed is not None:
            return streamed
        # The object changed twice while it was being read: the bytes answer as they always did, with no tag.
        response = await _serve_record_bytes(connector_obj, record, user_id, convert_to, open_ids=open_ids)
        response.headers.update(_validator_headers(None))
        return response

    response = await _serve_record_bytes(connector_obj, record, user_id, convert_to, open_ids=open_ids)
    if etag is not None:
        # The tag names the bytes only if the stored object did not change while they were read.
        info2 = await _served_info(connector_obj, record)
        if not (info2 is not None and info2.trusted and info2.fingerprint == info1.fingerprint):
            etag = None
    if isinstance(response, Response):
        response.headers.update(_validator_headers(etag))
    return response


def _over_layer_cap(record: object) -> bool:
    """Whether the record says its original is over the layer cap: such an original is never compared with a layer
    (it would be read whole to learn that), so it takes its own path, byte ranges included. Read only for a request
    that asks for the layer."""
    size = getattr(record, "size_in_bytes", None)
    return isinstance(size, int) and size > ocr_viewing.max_layer_bytes()


def _released_when_sent(
    response: Response | StreamingResponse, release: Callable[[], None],
) -> Response | StreamingResponse:
    """``response``, with ``release`` called once when it has been sent: after its body and background task, when a
    client that went away closes its body, or when it is dropped unsent."""
    released = False

    def once() -> None:
        nonlocal released
        if not released:
            released = True
            release()

    background = response.background

    async def after() -> None:
        try:
            if background is not None:
                await background()
        finally:
            once()

    response.background = BackgroundTask(after)
    if isinstance(response, StreamingResponse):
        body = response.body_iterator

        async def held() -> AsyncGenerator[bytes | str, None]:
            try:
                async for chunk in body:
                    yield chunk
            finally:
                try:
                    close = getattr(body, "aclose", None)
                    if callable(close):
                        await close()
                finally:
                    once()

        response.body_iterator = held()
    weakref.finalize(response, once)
    return response


async def _serve_text_layer(
    connector_obj: BaseConnector,
    record: Record,
    user_id: str,
    org_id: str,
    config_service: ConfigurationService,
    named: tuple[str, str],
    *,
    emit_validators: bool,
    open_ids: OpenIds | None,
) -> Response | StreamingResponse:
    """The layered copy the record names, when the source holds exactly the bytes it was made from; else the original.

    The source is read first, as for any read of the original, so its refusals answer as they always do and nothing
    of the layer is read before them. The layer is served only when those bytes hash to the revision it was made from
    (``content_revision``, as indexing computes ``contentRev``): bytes the source changed since, or that it exports
    differently each time, get the original.
    """
    from app.modules.transformers.blob_storage import BlobStorage

    document_id, rev = named
    served, original = await _revision_of(
        await _serve_record_bytes(connector_obj, record, user_id, None, open_ids=open_ids), ocr_viewing.max_layer_bytes(),
    )
    layered = None
    if served is None and log_once("connectors.stream.layer_original_over_cap"):
        logger.info("ocr.layer_over_cap record_id=%s max_bytes=%d", record.id, ocr_viewing.max_layer_bytes())
    if served is not None and served == rev:
        layered = await ocr_viewing.read_layer(
            BlobStorage(logger, config_service), logger, org_id=org_id, record_id=record.id, document_id=document_id,
        )
    if layered is None:
        if emit_validators:
            original.headers.update(_validator_headers(None))
        return original
    await _discard(original)
    return Response(content=layered, media_type=MimeTypes.PDF.value, headers=_validator_headers(None))


# A chunk at least this large is hashed in a worker thread (hashlib releases the GIL), so the loop never waits on it.
_HASH_IN_THREAD_BYTES = 64 * 1024


async def _revision_of(
    response: Response | StreamingResponse, cap: int,
) -> tuple[str | None, Response | StreamingResponse]:
    """``(content_revision of the body, a response that still sends it)``; the revision is None for a body over ``cap``.

    A body is hashed as it arrives and never joined. A streamed one is held chunk by chunk only until it is sent again:
    the returned response lets go of each chunk once yielded, and past the cap it streams the rest untouched.
    """
    from app.modules.pipeline.fingerprint import content_revision

    if not isinstance(response, StreamingResponse):
        body = response.body
        if len(body) > cap:
            return None, response
        return await asyncio.to_thread(content_revision, body), response
    digest = hashlib.sha256()
    held: deque[bytes] = deque()
    size = 0
    over = False
    iterator = response.body_iterator
    try:
        async for chunk in iterator:
            part = chunk.encode() if isinstance(chunk, str) else bytes(chunk)
            held.append(part)
            size += len(part)
            if size > cap:
                over = True
                break
            if len(part) >= _HASH_IN_THREAD_BYTES:
                await asyncio.to_thread(digest.update, part)
            else:
                digest.update(part)
    except BaseException:
        # Not sent after all (a cancelled hash, a failed read): the source's stream and its cleanup end here.
        await _discard(response)
        raise

    async def replay() -> AsyncGenerator[bytes, None]:
        try:
            while held:
                yield held.popleft()
            if over:
                async for rest in iterator:
                    yield rest
        finally:
            # A client that goes away closes this; the source's own stream (an open file, a connection) closes with it.
            close = getattr(iterator, "aclose", None)
            if callable(close):
                await close()

    # The same value as content_revision of the joined bytes.
    revision = None if over else digest.hexdigest()[:16]
    return revision, StreamingResponse(
        replay(), status_code=response.status_code, headers=dict(response.headers),
        media_type=response.media_type, background=response.background,
    )


async def _discard(response: object) -> None:
    """Close a response that will not be sent: its body iterator and any background task it carries."""
    close = getattr(getattr(response, "body_iterator", None), "aclose", None)
    if callable(close):
        await close()
    background = getattr(response, "background", None)
    if background is not None:
        await background()


async def _serve_bound(
    connector_obj: BaseConnector,
    record: Record,
    info: StorageDocumentInfo,
    etag: str,
    plan: ByteRange | None,
) -> StreamingResponse | None:
    """Stream the verified object, whole or one range, bound to its version: the tag names exactly the bytes sent.

    If the object changed after it was verified (412 or 416 from the bound read), it is verified again and the
    new bytes are sent whole under their own tag, because the caller's range was against the old ones. A second
    change returns None and the caller serves the bytes untagged.
    """
    for attempt in range(2):
        try:
            response = await connector_obj.stream_record_bound(record, info, plan)  # type: ignore[attr-defined]
        except (BoundReadChanged, BoundReadOutOfRange):
            if attempt:
                return None
            fresh = await _served_info(connector_obj, record)
            fresh_tag = content_tag(record.id, fresh, "original")
            if fresh is None or fresh_tag is None:
                return None
            info, etag, plan = fresh, fresh_tag, None
            continue
        response.headers.update(_validator_headers(etag, ranges=True))
        return response
    return None


def wants_validators(headers: Mapping[str, str]) -> bool:
    """True when the caller sent ``If-None-Match`` or ``X-Record-Content-Open: 1``: only then is the stored version read."""
    return headers.get("if-none-match") is not None or headers.get("x-record-content-open") == "1"


def _without_validators(error: HTTPException) -> HTTPException:
    """A refusal or failure is never cached and never carries a validator, so tags cannot be probed."""
    headers = {k: v for k, v in (error.headers or {}).items() if k.lower() != "etag"}
    headers["Cache-Control"] = "no-store"
    error.headers = headers
    return error


async def _served_info(connector_obj: BaseConnector, record: Record) -> StorageDocumentInfo | None:
    """The connector's verified version of the bytes it would serve; None when it has none, on any failure."""
    served = getattr(connector_obj, "served_version", None)
    if not callable(served):
        return None
    try:
        info = await asyncio.wait_for(served(record), timeout=SERVED_VERSION_TIMEOUT_SECONDS)
    except Exception as e:  # total on purpose: the validator is an optimisation
        logger.debug("served_version unavailable (%s)", type(e).__name__)
        return None
    return info if isinstance(info, StorageDocumentInfo) else None


def _validator_headers(etag: str | None, *, ranges: bool = False) -> dict[str, str]:
    headers = {"Cache-Control": "private, no-store", "Accept-Ranges": "bytes" if ranges else "none"}
    if etag is not None:
        headers["ETag"] = etag
    return headers


def _openable_by_caller(request: Request, graph_provider: IGraphDBProvider, user_id: str, org_id: str) -> OpenIds:
    """Which of some records the caller can open: the user's access, less what a connected app's limit leaves out.
    A 503 when the graph cannot answer, as for the access to the record itself."""

    class _Openable:
        async def __call__(self, ids: set[str]) -> set[str]:
            found = await read_or_503(accessible_node_ids(graph_provider, ids, user_id, org_id))
            if found and connection_limit(request.state.user) is not None:
                found -= await ids_outside_connection(request, graph_provider, org_id, user_id, found)
            return found

        async def source_ids(self, ids: set[str]) -> dict[str, str]:
            docs = await read_or_503(graph_provider.get_records_by_record_ids(
                list(ids), org_id, raise_on_error=True, fields=("externalRecordId",),
            ))
            return {doc.get("_key") or doc.get("id"): doc.get("externalRecordId") for doc in docs}

    return _Openable()


async def _serve_record_bytes(
    connector_obj: BaseConnector,
    record: Record,
    user_id: str,
    convert_to: str | None,
    *,
    open_ids: OpenIds | None,
) -> Response | StreamingResponse:
    """The connector's bytes. Blocks name only the linked records ``open_ids`` admits; None (indexing) keeps them all."""
    buffer = await _invoke_connector_stream(connector_obj, record, user_id)
    if open_ids is not None:
        buffer = await with_openable_links(buffer, record, open_ids)

    if convert_to == MimeTypes.PDF.value:
        needs_conversion, record_name, file_extension = get_pdf_conversion_info(record)
        if needs_conversion:
            try:
                return await convert_buffer_to_pdf_stream(
                    buffer, record_name, file_extension, record_id=record.id,
                )
            except HTTPException:
                raise
            except Exception as e:
                logger.error("Error converting connector record to PDF: %s", str(e), exc_info=True)
                raise HTTPException(
                    status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                    detail="Failed to convert file to PDF",
                ) from e

    return buffer


@router.get("/api/v1/internal/records/{record_id}/content", response_model=None)
@inject
async def get_record_content_internal(
    request: Request,
    record_id: str,
    version: int | None = Query(None, ge=0, description="Registry version (ARTIFACT records only)"),
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service]),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.RECORD_CONTENT)),
) -> Response | StreamingResponse:
    """ACL-enforcing record-content endpoint for the agent (query service).

    Auth: service token with scope ``record:content`` carrying orgId and userId,
    verified by the auth middleware and ``require_service_token``.
    - Requires `userId` — the endpoint refuses a token without it to avoid
      silently degrading into an admin path.
    - Runs `check_record_access_with_details` independently (never trusts the
      caller) and rejects on org mismatch rather than widening.
    - Builds the connector with `is_admin=False` — the agent acts as the
      requesting user.
    - A run of a connected app with a limit names it in the token (`readerLimit`):
      the record and the linked items it names are held to it.

    This route must NOT share auth logic with the indexing admin path
    (`/api/v1/internal/stream/record/{id}/`) which runs `is_admin=True`.
    """
    try:
        org_id = claims.get("orgId")
        user_id = claims.get("userId")
        if not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="Token missing orgId",
            )
        if not user_id:
            # Deliberate: a JWT without userId must not silently become an admin read.
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Token missing userId — this endpoint requires a user-bound token",
            )

        record = await get_record_or_503(graph_provider, record_id)
        if not record:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")

        # Org mismatch: reject rather than widen. A record with no org cannot be
        # confined to one, so it is refused as well. Same response as a missing
        # record, as `stream_record` gives, so no caller can probe another org's ids.
        if not record.org_id or record.org_id != org_id:
            logger.warning(
                "get_record_content_internal: org mismatch record=%s record_org=%r token_org=%s",
                record_id, record.org_id, org_id,
            )
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")

        # Independent ACL check — never trust the caller. Denied reads look
        # exactly like a missing record so the route is no existence oracle.
        # The check is of the version served.
        version = _version_to_serve(record, version)
        if not await read_or_503(can_read_record(
            graph_provider, user_id=user_id, org_id=org_id, record=record, version=version,
        )):
            logger.warning(
                "get_record_content_internal: access denied user=%s record=%s", user_id, record_id,
            )
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")
        if bind_reader_limit(request, claims) and not is_chat_content(record) and await ids_outside_connection(
            request, graph_provider, org_id, user_id, [record_id],
        ):
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")
        await refuse_hidden_demo_record(graph_provider, config_service, org_id, user_id, getattr(record, "connector_id", None))

        return await _resolve_record_content_response(
            record=record,
            org_id=org_id,
            user_id=user_id,
            is_admin=False,
            convert_to=None,
            version=version,
            request=request,
            config_service=config_service,
            graph_provider=graph_provider,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Unexpected error in get_record_content_internal: %s", str(e), exc_info=True)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("open this file"),
        ) from e


async def _publication_raw_read(
    graph_provider: IGraphDBProvider,
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
    record_id: str,
    *,
    allow_full: bool,
    denied: HTTPException,
) -> None:
    """For a record the user cannot read themselves (P2.13, D21): returns when a live ``full`` publication discloses
    it to them and ``allow_full``; an ``answer_only`` one is a typed 403; anything else raises ``denied`` (today's).

    Not for a chat's file (`is_chat_content`): it is in no collection, and its own check has refused it."""
    publications = KnowledgePublications(graph_provider, config_service)
    if not await publications.enabled():
        raise denied
    decision = await publications.read_decision(user_id, org_id, record_id, own=False)
    try:
        granted = require_raw(decision)
    except PublicationAnswerOnly as refused:
        logger.warning("publications.raw_read_refused reason=%s surface=record_route", refused.reason_code)
        raise HTTPException(
            status_code=refused.http_status,
            detail={"code": refused.reason_code, "message": "This record was published for answers only"},
        ) from refused
    if not (granted and allow_full):
        raise denied


async def _published_record_details(record_id: str, doc: dict | None) -> dict:
    """The details answer for a record a live ``full`` publication discloses to a reader without access of their
    own (H2): the record, read-only through the publication; the KB, folder and metadata are its owners' view."""
    if not doc:
        raise HTTPException(status_code=404, detail="You do not have access to this record")
    record = {key: value for key, value in (await shown_api_record(doc)).items() if key not in ("_key", "_id", "_rev")}
    record["id"] = doc.get("_key") or doc.get("id") or record_id
    return {
        "record": {
            **dict.fromkeys(RECORD_FIELDS_ANSWERED_AS_NULL), **record,
            "fileRecord": None, "mailRecord": None, "ticketRecord": None,
        },
        "knowledgeBase": None,
        "folder": None,
        "metadata": None,
        "permissions": [{
            "id": record["id"],
            "name": record.get("recordName"),
            "type": record.get("recordType"),
            "relationship": "READER",
            "accessType": "PUBLICATION",
        }],
    }


def _refuse_artifact_not_served(record: Record) -> None:
    """A staged, temporary or removed artifact is served to nobody, its owner included."""
    if isinstance(record, ArtifactRecord):
        from app.services.artifact_registry.gallery import ArtifactDisplayPolicy
        if not ArtifactDisplayPolicy.is_user_visible_record(record):
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="Record not found",
            )
        if record.lifecycle_status == LifecycleStatus.SOURCE_REMOVED:
            # Its content went with the record it was made from: the tombstone has no bytes to serve.
            raise HTTPException(
                status_code=HttpStatusCode.GONE.value,
                detail={"code": "ARTIFACT_SOURCE_REMOVED", "message": "This file was removed because its source was deleted."},
            )


async def _authorize_link_read(
    graph_provider: IGraphDBProvider, org_id: str, user_id: str, record: Record, version: int | None,
) -> None:
    """The reader's check behind a file link, minting it or following it: the same as before a stream, so a link opens
    nothing the stream refuses. `version` is the one the link serves (`_version_to_serve`). 404 for a record they may
    not read, an artifact made from something they can't open included (`resolve_read_access`)."""
    granted = await read_or_503(resolve_read_access(
        graph_provider, user_id=user_id, org_id=org_id, record=record, version=version,
    ))
    if granted is None:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")
    _refuse_artifact_not_served(record)


class ReindexFailedRequest(BaseModel):
    connector: str  # GOOGLE_DRIVE, GOOGLE_MAIL, KNOWLEDGE_BASE
    origin: str     # CONNECTOR, UPLOAD


async def get_validated_connector_instance(
    connector_id: str,
    request: Request,
) -> dict[str, Any]:
    """
    FastAPI dependency to validate user authentication, retrieve connector instance,
    check beta access, and verify permissions.

    This dependency centralizes common validation logic used across multiple
    connector instance update endpoints to reduce code duplication.

    Args:
        connector_id: Unique connector instance key
        request: FastAPI request object

    Returns:
        Dictionary containing the validated connector instance

    Raises:
        HTTPException: 401 if not authenticated, 404 if instance not found,
                      403 for permission violations or beta access issues
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry

    # Extract user information
    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")
    is_admin = is_request_admin(request)

    # Validate authentication
    if not user_id or not org_id:
        raise HTTPException(
            status_code=HttpStatusCode.UNAUTHORIZED.value,
            detail="User not authenticated"
        )

    # Retrieve connector instance
    instance = await connector_registry.get_connector_instance(
        connector_id=connector_id,
        user_id=user_id,
        org_id=org_id,
        is_admin=is_admin
    )

    if not instance:
        logger.info(f"Connector instance {connector_id} not found or access denied")
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value,
            detail=not_found("This connector")
        )

    # Check beta connector access
    connector_type = instance.get("type", "")
    await check_beta_connector_access(connector_type, request)

    # Validate permissions
    if instance.get("scope") == ConnectorScope.TEAM.value and not is_admin:
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail="Only administrators can update team connectors"
        )

    if instance.get("createdBy") != user_id and not is_admin:
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail="Only the creator or an administrator can update this connector"
        )

    if instance.get("scope") == ConnectorScope.PERSONAL.value and instance.get("createdBy") != user_id:
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail="Only the creator can update this connector"
        )

    return instance


_LOCK_STATUS_MESSAGES: dict[str, str] = {
    AppStatus.FULL_SYNCING.value: "A full sync is in progress. Please wait and try again.",
    AppStatus.SYNCING.value: "A sync is already in progress. Please wait and try again.",
    AppStatus.QUEUED.value: ("A sync is already queued for this connector and will start shortly."),
}


def _check_connector_not_deleting(instance: dict[str, Any]) -> None:
    """Raise 409 if the connector is being deleted: nothing may turn it on, change it or sync it again."""
    if instance.get("status") == APP_STATUS_DELETING:
        raise HTTPException(status_code=HttpStatusCode.CONFLICT.value, detail="This connector is being deleted.")


def _check_connector_not_locked(instance: dict[str, Any]) -> None:
    """Raise 409 if the connector instance is being deleted or currently locked (isLocked=True).

    Picks a descriptive message based on the current app status so the user
    understands exactly what is blocking their operation.
    """
    _check_connector_not_deleting(instance)
    if instance.get("isLocked"):
        status = instance.get("status", "")
        detail = _LOCK_STATUS_MESSAGES.get(
            status,
            "Another operation is in progress. Please wait and try again.",
        )
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            detail=detail,
        )


def _is_local_fs_connector_type(connector_type: str) -> bool:
    return (connector_type or "").strip().upper().replace(" ", "_") == Connectors.LOCAL_FS.value


def _local_fs_owner_claim(
    connector_id: str, instance: dict[str, Any], body: dict[str, Any]
) -> dict[str, Any]:
    """Owner-device fields to write when enabling a Local FS connector.

    Raises 409 when the caller is not the owner device. The code leads the
    detail string because Node forwards Python's ``detail`` only as a message.
    """
    device_id = str(body.get("deviceId") or "").strip()
    device_name = str(body.get("deviceName") or "").strip()
    owner_id = instance.get(ConnectorStateKeys.OWNER_DEVICE_ID)
    owner_name = instance.get(ConnectorStateKeys.OWNER_DEVICE_NAME)

    if not owner_id:
        if not device_id:
            raise HTTPException(
                status_code=HttpStatusCode.CONFLICT.value,
                detail=(
                    f"{ConnectorErrorCodes.DESKTOP_UNCLAIMED}: Connector {connector_id} has no "
                    "owner device yet. Enable sync from the desktop app on the machine that "
                    "owns the folder."
                ),
            )
        return {
            ConnectorStateKeys.OWNER_DEVICE_ID: device_id,
            ConnectorStateKeys.OWNER_DEVICE_NAME: device_name or None,
        }

    if device_id != owner_id:
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            detail=(
                f"{ConnectorErrorCodes.DESKTOP_OWNED_BY_OTHER_DEVICE}: Connector {connector_id} "
                f"is owned by device '{owner_name or owner_id}'. Enable sync from the desktop "
                "app on that machine."
            ),
        )
    if device_name and device_name != owner_name:
        return {ConnectorStateKeys.OWNER_DEVICE_NAME: device_name}
    return {}


async def require_connector_not_locked(
    connector_id: str,
    request: Request,
) -> None:
    """FastAPI dependency that raises 409 if the connector instance is currently locked.

    Fetches the connector instance using the authenticated user context (populated
    by the global authMiddleware) and delegates to _check_connector_not_locked.
    If the instance is not found, this dependency does nothing — the route handler
    is responsible for its own 404 check.
    """
    connector_registry = request.app.state.connector_registry
    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")
    is_admin = is_request_admin(request)

    instance = await connector_registry.get_connector_instance(
        connector_id=connector_id,
        user_id=user_id,
        org_id=org_id,
        is_admin=is_admin,
    )

    if instance:
        _check_connector_not_locked(instance)


async def require_connector_not_locked_for_record(
    record_id: str,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> None:
    """Raise 409 if the record's connector is locked. Used by reindex record route."""
    record = await get_document_or_503(graph_provider, record_id, CollectionNames.RECORDS.value)
    if not record:
        return
    if record.get("origin") != OriginTypes.CONNECTOR.value:
        return
    connector_id = record.get("connectorId")
    if not connector_id:
        return
    app_doc = await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value)
    if app_doc:
        _check_connector_not_locked(app_doc)


async def require_connector_not_locked_for_record_group(
    record_group_id: str,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> None:
    """Raise 409 if the record group's connector is locked. Used by reindex record group route."""
    record_group = await get_document_or_503(graph_provider, record_group_id, CollectionNames.RECORD_GROUPS.value)
    if not record_group:
        return
    connector_id = record_group.get("connectorId")
    if not connector_id:
        return
    app_doc = await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value)
    if app_doc:
        _check_connector_not_locked(app_doc)


def _parse_comma_separated_str(value: str | None) -> list[str] | None:
    """Parses a comma-separated string into a list of strings, filtering out empty items."""
    if not value:
        return None
    return [item.strip() for item in value.split(',') if item.strip()]

def _sanitize_app_name(app_name: str) -> str:
    return app_name.replace(" ", "").lower()


def _trim_config_values(
    *,
    obj: str | int | float | bool | None | list[Any] | dict[str, Any],
    path: str = "",
) -> str | int | float | bool | None | list[Any] | dict[str, Any]:
    """
    Recursively trims leading and trailing whitespace from string values in a configuration object.
    Skips certain fields that may contain intentional whitespace (like certificates, keys, etc.)

    Only trims string values. Preserves:
    - Booleans (True/False)
    - Numbers (int, float)
    - Date/datetime objects
    - Other non-string types

    Args:
        obj: The object to trim (can be str, int, float, bool, None, list, or dict)
        path: Current path in the object (for tracking nested fields)

    Returns:
        A new object with trimmed string values (same type as input)
    """
    if obj is None:
        return obj

    # Fields that should NOT be trimmed (they may contain intentional whitespace)
    skip_trim_fields = {
        'certificate', 'privatekey', 'private_key', 'privatekeypassphrase', 'credentials', 'oauth',
        'json', 'jsondata', 'client_secret', 'clientsecret', 'secret',
        'token', 'accesstoken', 'refreshtoken'
    }

    # If it's a string, trim it (unless it's in a skip list)
    if isinstance(obj, str):
        # Check if current field name should be skipped
        field_name = path.split('.')[-1] if '.' in path else path
        if field_name.lower() in skip_trim_fields:
            return obj
        return obj.strip()

    # If it's a list, recursively trim each element
    if isinstance(obj, list):
        return [_trim_config_values(obj=item, path=f"{path}[{i}]") for i, item in enumerate(obj)]

    # If it's a dict, recursively trim each property
    if isinstance(obj, dict):
        trimmed = {}
        for key, value in obj.items():
            new_path = f"{path}.{key}" if path else key
            trimmed[key] = _trim_config_values(obj=value, path=new_path)
        return trimmed

    # Preserve all other types as-is:
    # - Booleans (isinstance(obj, bool))
    # - Numbers (isinstance(obj, (int, float)))
    # - Date/datetime objects (isinstance(obj, (datetime, date)))
    # - Other types
    return obj


def _trim_connector_config(config: dict[str, Any]) -> dict[str, Any]:
    """
    Trims whitespace from connector configuration before saving.
    This ensures consistent data without leading/trailing spaces.

    Args:
        config: The configuration dictionary to trim

    Returns:
        A new configuration dictionary with trimmed values
    """
    if not config or not isinstance(config, dict):
        return config

    trimmed_config = config.copy()

    for section in ["auth", "sync", "filters"]:
        if section in trimmed_config and isinstance(trimmed_config[section], dict):
            trimmed_config[section] = _trim_config_values(obj=trimmed_config[section], path=section)

    return trimmed_config


_OWNER_TOKEN_KEYS = frozenset({OAuthConfigKeys.CREDENTIALS, "oauth"})

# Older Google Workspace connectors keep their service-account key as flat ``auth`` keys,
# which no schema describes (GoogleClient's legacy path), so its one secret is named here.
_LEGACY_SERVICE_ACCOUNT_SECRET_KEYS = frozenset({"private_key"})


def _schema_marks_secret(field: object) -> bool:
    # BookStack's ``token_secret`` is a PASSWORD input without ``isSecret``, so either marker counts.
    return isinstance(field, dict) and bool(field.get("isSecret") or field.get("fieldType") == "PASSWORD")


async def _secret_auth_field_names(connector_registry: ConnectorRegistry, connector_type: str) -> frozenset[str]:
    """Auth fields the connector's registry schemas mark secret, plus its OAuth app's secret fields.

    The OAuth ones matter because ``PUT /config`` stores a ``clientSecret`` sent in ``auth``.
    """
    names = set(_get_secret_oauth_field_names_from_registry(connector_type)) | _LEGACY_SERVICE_ACCOUNT_SECRET_KEYS
    metadata = await connector_registry.get_connector_metadata(connector_type)
    if not isinstance(metadata, dict):
        metadata = {}
    schemas = ((metadata.get(OAuthConfigKeys.CONFIG) or {}).get(OAuthConfigKeys.AUTH) or {}).get("schemas")
    if isinstance(schemas, dict):
        for schema in schemas.values():
            fields = schema.get("fields") if isinstance(schema, dict) else None
            names.update(field["name"] for field in fields or [] if _schema_marks_secret(field) and field.get("name"))
    # The OAuth save paths accept the snake_case spelling of these fields too.
    names.update({name.replace("Secret", "_secret") for name in names})
    return frozenset(names)


def _config_for_response(config: dict[str, Any], secret_auth_fields: frozenset[str]) -> dict[str, Any]:
    """Copy of a stored connector config that is safe to return.

    The owner's tokens never leave the server, and each stored secret in ``auth`` comes
    back as ``REDACTED_PLACEHOLDER``, which a save treats as "keep the stored value".
    """
    response = {key: value for key, value in config.items() if key not in _OWNER_TOKEN_KEYS}
    auth = response.get(OAuthConfigKeys.AUTH)
    if isinstance(auth, dict):
        response[OAuthConfigKeys.AUTH] = {
            key: REDACTED_PLACEHOLDER if key in secret_auth_fields and value else value
            for key, value in auth.items()
        }
    return response


def _without_masked_secrets(auth: dict[str, Any], secret_auth_fields: frozenset[str]) -> dict[str, Any]:
    """Drop secrets sent back as the mask, so merging the save keeps what is stored."""
    return {
        key: value
        for key, value in auth.items()
        if not (key in secret_auth_fields and value == REDACTED_PLACEHOLDER)
    }


async def _save_if_unchanged(config_service: ConfigurationService, path: str, read: Any, new_value: dict[str, Any]) -> bool:  # noqa: ANN401
    """``update_config`` for a save whose new value was built from ``read``, the value this request read: written only
    while the stored value is still that one. When another save changed it meanwhile, the write is refused with
    ``ConfigConflict`` (409, nothing written), so the admin reloads instead of the last save silently winning."""

    def replace(current: Any) -> Any:  # noqa: ANN401
        if (current or {}) != (read or {}):
            raise ConfigConflict(path)
        return new_value

    return await config_service.update_config(path, replace)


async def _read_for_save(config_service: ConfigurationService, path: str, **get_kwargs: Any) -> tuple[Any, bool]:  # noqa: ANN401
    """``(stored value, replacing)`` for a save that merges the stored value into a new one.

    A value that cannot be read raises (503), unless this request is an explicit replacement (``replaceUnreadable``, see
    ``app.config.replace_unreadable``) of a key whose secret fields the registry lists: the value is then taken as absent
    and ``replacing`` is true, so the route builds the whole new value from the request. The write that follows is
    ``update_config``, which checks the grant and that every listed secret field is fresh.
    """
    try:
        return await config_service.get_config(path, **get_kwargs), False
    except SecretUnavailable:
        return await config_service.get_config_for_save(path, default=get_kwargs.get("default")), True


async def _required_secret_auth_fields(
    connector_registry: ConnectorRegistry, connector_type: str, auth_type: str
) -> frozenset[str]:
    """The secret auth fields a connector instance of ``auth_type`` keeps in its own config and must supply when its
    unreadable config is replaced: those its registry schema marks secret and required. An OAUTH connector keeps its
    secrets in its OAuth app (``/services/oauth/<type>``), so it has none here."""
    if auth_type.upper() == AuthType.OAUTH:
        return frozenset()
    metadata = await connector_registry.get_connector_metadata(connector_type)
    if not isinstance(metadata, dict):
        return frozenset()
    schemas = ((metadata.get(OAuthConfigKeys.CONFIG) or {}).get(OAuthConfigKeys.AUTH) or {}).get("schemas")
    schema = schemas.get(auth_type.upper()) if isinstance(schemas, dict) else None
    fields = schema.get("fields") if isinstance(schema, dict) else None
    return frozenset(
        field["name"]
        for field in fields or []
        if _schema_marks_secret(field) and field.get("required") and field.get("name")
    )


def _require_secrets_entered_again(auth: object, required: frozenset[str]) -> None:
    """400 when an explicit replacement of an unreadable connector config leaves a required secret field empty."""
    given = auth if isinstance(auth, dict) else {}
    missing = sorted(name for name in required if not (isinstance(given.get(name), str) and given[name].strip()))
    if missing:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="The stored settings cannot be read, so every secret field must be entered again: " + ", ".join(missing),
        )


async def _auth_schema_fields(connector_registry: ConnectorRegistry, connector_type: str) -> list[Any]:
    """Every auth field the connector's registry schemas declare."""
    metadata = await connector_registry.get_connector_metadata(connector_type)
    schemas = ((metadata.get(OAuthConfigKeys.CONFIG) or {}).get(OAuthConfigKeys.AUTH) or {}).get("schemas") if isinstance(metadata, dict) else None
    return [
        field
        for schema in (schemas.values() if isinstance(schemas, dict) else [])
        for field in (schema.get("fields") if isinstance(schema, dict) else None) or []
    ]


def _refuse_kept_secret_for_new_address(
    sent_auth: dict[str, Any], stored_auth: dict[str, Any] | None, secret_auth_fields: frozenset[str], fields: list[Any],
) -> None:
    """400 when a save keeps a stored secret (sent back masked) while it moves the server."""
    if kept_secret_follows_new_address(sent_auth, stored_auth, secret_auth_fields, fields):
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=CREDENTIAL_REENTRY_MESSAGE)


def _require_auth_is_object(auth: object, *, allow_null: bool = False) -> None:
    """400 when a supplied ``auth`` is not an object; the save paths read it as a dict."""
    if not isinstance(auth, dict) and not (allow_null and auth is None):
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="Auth configuration must be an object.",
        )


def _require_filter_sections_are_objects(filters: object, connector_type: str | None = None) -> None:
    """400 when ``filters.sync`` / ``filters.indexing`` or its ``values`` is present but not an object.

    The merge below stores the section verbatim, and a stored ``null`` section or
    a non-object ``values`` later breaks ``load_connector_filters`` at sync time.
    """
    if not isinstance(filters, dict):
        return
    for key in ("sync", "indexing"):
        if key in filters and not isinstance(filters[key], dict):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"filters.{key} must be an object",
            )
        values = filters.get(key, {}).get("values")
        if values is not None and not isinstance(values, dict):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"filters.{key}.values must be an object",
            )
        if isinstance(values, dict):
            _require_filter_rows_are_readable(values, key, connector_type)


_CODE_ENTRY_ROWS = CODE_ENTRY_ROWS
# Connectors whose run reads every saved filter strictly (an unreadable row stops the run): what is saved must be what the run can read.
_STRICT_FILTER_CONNECTORS = STRICT_FILTER_CONNECTORS


def _require_filter_rows_are_readable(values: dict, section: str, connector_type: str | None) -> None:
    """400 when a pin or an Include row is one the sync would not read: an empty operator over values, no type, an unknown operator, a null row.

    A lenient read skips such a row, and an Include row that reads as absent reads as removed entries. The connectors that read strictly
    (``_STRICT_FILTER_CONNECTORS``) are held to the same for every row by ``_settle_filter_rows``, which knows the stored rows."""
    if connector_type in _STRICT_FILTER_CONNECTORS or section != "sync":
        return
    rows = {key: values[key] for key in _CODE_ENTRY_ROWS if key in values}
    try:
        FilterCollection.from_dict(rows, logger, strict=True)
    except FilterSettingsUnavailableError as why:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"{why}. Send the row as the dashboard does, with its operator and type.",
        ) from why


def _settle_filter_rows(new_config: dict[str, Any], existing_config: object, connector_type: str | None) -> None:
    """For a connector whose run reads every saved filter strictly: 400 for a row it would refuse, so what is saved is what the run can read.

    A refused row identical to the stored one is not the sender's doing (the dashboard sends the stored rows back unchanged, and a save of anything
    else would be refused for it): it is left as it is, and the run keeps stopping on it until it is saved again, as it does for a row stored today.
    Nothing is dropped here: dropping a row widens what the connector syncs, and changes what the save stamps."""
    if connector_type not in _STRICT_FILTER_CONNECTORS:
        return
    filters = new_config.get("filters")
    if not isinstance(filters, dict):
        return
    stored_filters = copy.deepcopy((existing_config.get("filters") if isinstance(existing_config, dict) else None) or {})
    # The request was trimmed and then went through ``_normalize_filter_sections`` (a boolean indexing switch gains its type and operator): the stored rows are
    # trimmed and normalized the same way, in the same order, for the comparison, or a stored refused row the dashboard sends back unchanged would no longer
    # equal it and every save would be refused.
    trimmed_stored = _trim_config_values(obj=stored_filters, path="filters")
    stored_filters = trimmed_stored if isinstance(trimmed_stored, dict) else {}
    _normalize_filter_sections(stored_filters)
    # The merged config holds the request's rows, and for a section the request did not send, the stored rows as they were. Both sides go through the one
    # normalizer for the comparison (a copy: what is saved is what the route stored), so a row that is the stored one, sent or carried over, compares equal.
    compared = _trim_config_values(obj=copy.deepcopy(filters), path="filters")      # trimmed like the stored side, then normalized
    if isinstance(compared, dict):
        _normalize_filter_sections(compared)
    else:
        compared = {}
    for section in ("sync", "indexing"):
        values = (filters.get(section) or {}).get("values") if isinstance(filters.get(section), dict) else None
        if not isinstance(values, dict):
            continue
        stored_section = stored_filters.get(section) if isinstance(stored_filters, dict) else None
        stored_values = (stored_section.get("values") if isinstance(stored_section, dict) else None) or {}
        # The request was trimmed before it got here (``_trim_connector_config``): the stored rows are trimmed the same way, so an untouched row that holds
        # whitespace still compares equal.
        stored_values = _trim_config_values(obj=stored_values, path="filters") if isinstance(stored_values, dict) else {}
        for key, row in values.items():
            why = refusal_of(key, row)
            if why is None:
                continue
            compared_row = ((compared.get(section) or {}).get("values") or {}).get(key, row) if isinstance(compared.get(section), dict) else row
            if isinstance(stored_values, dict) and key in stored_values and stored_values[key] in (row, compared_row):
                logger.warning("connector.filters.stored_row_unreadable section=%s key=%s", section, key)
                continue
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"{why}. Send the row as the dashboard does, with its operator and type.",
            ) from why


def _strictly_readable(name: str, entry: dict[str, Any]) -> bool:
    """Whether a strict filter load (``read_saved_filters``) would accept this entry rather than stop the sync."""
    if "operator" not in entry or "type" not in entry:
        return False
    try:
        FilterCollection.from_dict({name: entry}, strict=True)
    except FilterSettingsUnavailableError:
        return False
    return True


def _normalize_filter_sections(filters: object) -> None:
    """Store an indexing filter where the loaders read it. Refusing the request instead would break callers the server
    has always accepted.

    The loaders skip a filter without ``operator`` or ``type`` (FilterCollection.from_dict; a strict loader refuses
    it), and every indexing filter is a boolean: one sent with a boolean value and neither gets ``boolean`` / ``is``,
    so a manual-indexing switch saved that way takes effect. Every loader reads only ``filters.<section>.values``: an
    indexing filter beside ``values`` that the strict loader reads is moved into it (one already in ``values`` wins),
    so the replaced section keeps it rather than dropping the saved filters, manual indexing among them. Any other
    stays where it was sent and is ignored, as before: moved, it would stop a strict loader's sync. Sync filters are
    stored as sent: moved, one would change the sync scope (and owe a full sync) or meet validation it never met.
    Runs after ``_require_filter_sections_are_objects``.
    """
    if not isinstance(filters, dict):
        return
    section = filters.get("indexing")
    if not isinstance(section, dict):
        return
    beside = [entry for name, entry in section.items() if name != "values"]
    for entry in [*beside, *(section.get("values") or {}).values()]:
        if isinstance(entry, dict) and isinstance(entry.get("value"), bool) and entry.get("type", "boolean") == "boolean":
            entry.setdefault("type", "boolean")
            entry.setdefault("operator", "is")
    misplaced = [
        name for name, entry in section.items()
        if name != "values" and isinstance(entry, dict) and _strictly_readable(name, entry)
    ]
    if misplaced:
        values = section["values"] = section.get("values") or {}
        for name in misplaced:
            values.setdefault(name, section.pop(name))


def _saved_sync_values(config: object) -> dict[str, Any]:
    """A copy of the sync filter values saved in ``config``, taken before a save merges into it."""
    filters = config.get("filters") if isinstance(config, dict) else None
    sync = filters.get("sync") if isinstance(filters, dict) else None
    values = sync.get("values") if isinstance(sync, dict) else None
    return copy.deepcopy(values) if isinstance(values, dict) else {}


def _require_valid_auth_config(
    connector_type: str, auth_config: dict[str, Any], *, scope: object = None, auth_type: object = None,
) -> None:
    """400 when the connector rejects the auth settings a save would store.

    ``scope`` is the instance's, from the server's record or the validated create request,
    never a field of the settings: it decides which addresses the settings may name. None
    gets the strict rule. ``auth_type`` is the one the instance gets (the create request's),
    never a field of the settings: it picks which checks run."""
    connector_cls = ConnectorFactory.get_connector_class(connector_type.replace(" ", ""))
    if connector_cls is None:
        return
    if isinstance(auth_type, str) and auth_type.strip():
        auth_config = {**auth_config, "authType": auth_type}
    problems = connector_cls.auth_config_problems(auth_config, public_only=public_only_for_scope(scope))
    if problems:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=problems[0])


async def _owe_full_sync(
    connector_registry: ConnectorRegistry, connector_id: str, user_id: str, org_id: str, is_admin: bool, logger: logging.Logger,  # noqa: FBT001
    *, indexing_changed: bool = False,
) -> None:
    """Record that the next sync must be a full one, before the filters that make it so are saved.

    Written first, so a failure here refuses the save and a retry still sees the change; written after, a failed write would leave the new
    filters stored with no sync owed, and the retry (which compares equal values) would never write it. An indexing filter change stamps
    ``INDEXING_FILTERS_CHANGED_AT`` here too, for the same reason: the full sync de-indexes only with it. The stamp is a cut-off (records
    indexed before it), so stamping before the save is safe, and the caller's update after the save moves it to the save's time.

    The caller writes it once more in its instance update after the save. The route checks ``isActive`` only once, so an enable racing
    the save can start a sync that sees this flag, clears it and reads the old filters; the second write keeps a full sync owed for
    the new ones. At worst a run that already read the new filters runs full once more.
    """
    updates: dict[str, object] = {ConnectorStateKeys.PENDING_FULL_SYNC: True}
    if indexing_changed:
        updates[ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT] = get_epoch_timestamp_in_ms()
    owed = await connector_registry.update_connector_instance(
        connector_id=connector_id,
        updates=updates,
        user_id=user_id,
        org_id=org_id,
        is_admin=is_admin,
        raise_on_error=True,
    )
    if not owed:
        # The registry answers None only when the instance is gone or not the caller's: a store failure raises.
        logger.info("connector.update.not_found connector_id=%s op=owe_full_sync", connector_id)
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value,
            detail=not_found("This connector"),
        )


async def _validate_sync_filter_selections(
    connector_registry: ConnectorRegistry,
    connector_type: str,
    config: dict[str, Any],
    action: str,
    *,
    stored_sync_values: object = None,
    new_folder_rules: bool = False,
) -> None:
    """400 when a required sync filter (e.g. the one repository) is not set in ``config``.

    Save routes pass the *merged* config so a partial PUT cannot clear the field.

    With ``new_folder_rules`` (the save routes) folder values that are not in
    ``stored_sync_values`` (the sync filter values read before the merge) are
    also held to the newer folder rules, and each filter's rule to the ones its
    field offers. A saved value or rule keeps working as before, so it never
    blocks a save that keeps it, nor enabling the connector.

    ``connector_type`` must be the instance's ``type`` verbatim: registry lookup is
    exact-match on the registered name ("GitHub Teams"), so an upper- or lower-cased
    variant resolves to no metadata and skips validation entirely.
    """
    sync_values = ((config.get("filters") or {}).get("sync") or {}).get("values") or {}
    # Exclude entries are checked whatever the metadata says: a connector the registry does not know cannot be the reason a
    # pattern git reads differently is stored (and stored values are never judged again).
    path_problems = (
        exclude_path_problems(sync_values, stored_sync_values)
        + entry_problems(sync_values, stored_sync_values, nested=entries_nested(connector_type))
        if new_folder_rules and isinstance(sync_values, dict) else []
    )
    metadata = await connector_registry.get_connector_metadata(connector_type)
    if new_folder_rules and isinstance(sync_values, dict):
        declared = {
            f.get("name")
            for f in (
                (metadata.get("config", {}).get("filters", {}).get("sync", {}).get("schema", {}).get("fields", []))
                if isinstance(metadata, dict) else []
            )
            if isinstance(f, dict)
        }
        # Pinned revisions and Include paths are repository filters: another connector type has no repository to look up, so the entries are refused
        # here instead of failing later in the lookup.
        added = set(entries_awaiting_lookup(sync_values)) - set(entries_awaiting_lookup(stored_sync_values))
        if added and not {SyncFilterKey.PINNED_REVISIONS.value, SyncFilterKey.INCLUDE_PATHS.value} <= declared:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Pinned Revisions and Include Paths are not available for this connector.",
            )
    if not isinstance(metadata, dict):
        if path_problems:
            raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=path_problems[0])
        return  # unknown connector type: nothing else to validate against
    schema_fields = (
        metadata.get("config", {})
        .get("filters", {})
        .get("sync", {})
        .get("schema", {})
        .get("fields", [])
    )
    schema_fields = [f for f in schema_fields if isinstance(f, dict)]
    sync_values = ((config.get("filters") or {}).get("sync") or {}).get("values") or {}
    sync_values = sync_values if isinstance(sync_values, dict) else {}
    folder_field = next(
        (f for f in schema_fields if f.get("name") == SyncFilterKey.FOLDER_PATHS.value), None,
    )
    problems = sync_filter_selection_problems(schema_fields, sync_values, action) + folder_path_problems(
        sync_values,
        path_style=str((folder_field or {}).get("pathStyle") or "posix"),
        wildcards=bool((folder_field or {}).get("folderWildcards")),
        stored=saved_folder_values(stored_sync_values, sync_values),
        new_rules=new_folder_rules and folder_field is not None,
    )
    problems += path_problems
    if new_folder_rules:
        problems += sync_filter_operator_problems(schema_fields, sync_values, stored_sync_values)
    connector_cls = ConnectorFactory.get_connector_class(connector_type.replace(" ", ""))
    if connector_cls is not None:
        problems += connector_cls.sync_filter_problems(sync_values)
    if new_folder_rules:
        # Last: every other check says more about what is wrong with the value.
        problems += unreadable_sync_filter_problems(schema_fields, sync_values, stored_sync_values)
    if problems:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=problems[0])


async def _canonicalise_code_entries(
    *,
    container: ConnectorAppContainer,
    connector_id: str,
    instance: dict[str, Any],
    connector_registry: ConnectorRegistry,
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
    is_admin: bool,
    new_config: dict[str, Any],
    stored_sync_values: dict[str, Any],
    logger: logging.Logger,
) -> None:
    """Write the pin and include entries of ``new_config`` in their stored form (repository id, qualified ref).

    One function for every route that saves filters. It does nothing (no connector is built, no call is made) unless an
    entry is new or changed in this save. A repository, branch or tag that does not exist is a 400 naming the entry.
    """
    from app.connectors.core.registry.code_repo_canonical import (
        CanonicalisationError,
        canonicalise_entries,
        needs_canonicalisation,
    )

    sync = ((new_config.get("filters") or {}).get("sync") or {})
    values = sync.get("values") if isinstance(sync, dict) else None
    if not isinstance(values, dict) or not needs_canonicalisation(values, stored_sync_values):
        return
    connector = _get_connector_from_container(container, connector_id) or await _ensure_connector_initialized(
        container=container, connector_id=connector_id, connector_type=instance.get("type", ""),
        connector_registry=connector_registry, graph_provider=graph_provider, user_id=user_id, org_id=org_id,
        is_admin=is_admin, logger=logger,
    )
    if connector is None or not getattr(connector, "data_source", None):
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="Sign in to this connector before saving pinned revisions or include paths: the repositories are looked up on save.",
        )
    try:
        await canonicalise_entries(values, connector, stored_sync_values)
    except CanonicalisationError as why:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=str(why)) from why  # user-written message


async def _validate_sync_custom_fields(
    connector_registry: ConnectorRegistry,
    connector_type: str,
    submitted: object,
    config: dict[str, Any],
) -> None:
    """400 listing every submitted sync setting outside its schema's rules (range, options, required)."""
    if not isinstance(submitted, dict):
        return
    metadata = await connector_registry.get_connector_metadata(connector_type)
    if not isinstance(metadata, dict):
        return
    fields = metadata.get("config", {}).get("sync", {}).get("customFields", [])
    current = config.get("sync") if isinstance(config.get("sync"), dict) else {}
    problems = sync_custom_field_problems([f for f in fields if isinstance(f, dict)], submitted, current)
    if problems:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=" ".join(problems))


def _caller_org_and_user(request: Request) -> tuple[str, str, bool]:
    """Return (org_id, user_id, is_indexing_service) for the signed-URL routes.

    Only an indexing service token (``connector:signedUrl``) may omit userId; the
    route's ``require_scopes`` opt-in is what admits it in the first place.
    """
    user = getattr(getattr(request, "state", None), "user", None)
    if user is None:
        raise HTTPException(
            status_code=HttpStatusCode.UNAUTHORIZED.value,
            detail="Authentication required",
        )
    org_id = str(user.get("orgId") or "").strip()
    if not org_id:
        raise HTTPException(
            status_code=HttpStatusCode.UNAUTHORIZED.value,
            detail="Authentication required",
        )
    user_id = str(user.get("userId") or "").strip()
    is_scoped = has_service_scope(user, TokenScopes.CONNECTOR_SIGNED_URL)
    if not user_id and not is_scoped:
        raise HTTPException(
            status_code=HttpStatusCode.UNAUTHORIZED.value,
            detail="Authentication required",
        )
    return org_id, user_id, is_scoped


@router.get(
    "/api/v1/{org_id}/{user_id}/{connector}/record/{record_id}/signedUrl",
    dependencies=[
        Depends(
            require_scopes(
                OAuthScopes.CONNECTOR_READ,
                service_scopes=(TokenScopes.CONNECTOR_SIGNED_URL,),
            )
        )
    ],
)
@inject
async def get_signed_url(
    request: Request,
    org_id: str,
    user_id: str,
    connector: str,
    record_id: str,
    signed_url_handler: SignedUrlHandler = Depends(Provide[ConnectorAppContainer.signed_url_handler]),
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict:
    """Get signed URL for a record. Session JWTs must match path org/user and
    have ACL. Scoped service tokens only need a matching org — they mint for
    the path user_id (indexing / Kafka signedUrlRoute)."""
    try:
        caller_org, caller_user, is_scoped = _caller_org_and_user(request)
        path_org = str(org_id or "").strip()
        path_user = str(user_id or "").strip()
        if caller_org != path_org:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found"
            )
        if not is_scoped and (not caller_user or caller_user != path_user):
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found"
            )

        record = await get_record_or_503(graph_provider, record_id)
        if not record:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found"
            )
        record_org = str(getattr(record, "org_id", "") or "").strip()
        if record_org != caller_org:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found"
            )

        mint_user = caller_user or path_user
        if not is_scoped:
            await _authorize_link_read(
                graph_provider, caller_org, mint_user, record, _version_to_serve(record, None),
            )
            await refuse_outside_connection(request, graph_provider, caller_org, mint_user, record_id)

        additional_claims = {
            "connector": connector,
            "purpose": SIGNED_URL_PURPOSE,
            "org_id": caller_org,
        }

        signed_url = await signed_url_handler.get_signed_url(
            record_id,
            caller_org,
            mint_user,
            additional_claims=additional_claims,
            connector=connector,
        )
        return {"signedUrl": signed_url}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting signed URL: {repr(e)}")
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=action_failed("open this file")) from e

@router.get("/api/v1/internal/stream/record/{record_id}/", response_model=None)
@inject
async def stream_record_internal(
    request: Request,
    record_id: str,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service]),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.CONNECTOR_SIGNED_URL)),
    *,
    allowPadding: bool = False,
) -> dict | StreamingResponse | None:
    """Stream a record's bytes to the indexing service.

    Admin-level read (no per-user ACL), so it is gated by an indexing service token
    and confined to that token's org.
    """
    try:
        logger.debug(f"Stream Record Start: {time.time()}")
        org_id = claims.get("orgId")
        if not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="Missing orgId in token"
            )

        record_task = get_record_or_503(graph_provider, record_id)
        org_task = get_org_or_503(graph_provider, org_id)
        record, org = await asyncio.gather(record_task, org_task)

        if not record:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")

        # Same response as a missing record, so a token for one org cannot probe another's.
        # A record with no org cannot be confined to one, so it is refused as well.
        if not record.org_id or record.org_id != org_id:
            logger.warning(
                "stream_record_internal: org mismatch record=%s record_org=%r token_org=%s",
                record_id, record.org_id, org_id,
            )
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")

        if not org:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Organization not found")

        _refuse_placeholder_content(record)

        effective_org_id = org_id
        token_user_id = claims.get("userId")

        connector_name = record.connector_name.value.lower().replace(" ", "")
        container: ConnectorAppContainer = request.app.container
        if connector_name == Connectors.KNOWLEDGE_BASE.value.lower() or connector_name is None:
            endpoints = await config_service.get_config(
                config_node_constants.ENDPOINTS.value
            )
            storage_url = endpoints.get("storage").get("endpoint", DefaultEndpoints.STORAGE_ENDPOINT.value)
            buffer_url = f"{storage_url}/api/v1/document/internal/{record.external_record_id}/buffer"
            jwt_payload  = {
                "orgId": effective_org_id,
                "scopes": ["storage:token"],
            }
            token = await generate_jwt(config_service, jwt_payload)
            # Get the correct MIME type from the record
            mime_type = get_mime_type_from_record(record)
            try:
                return await relay_stored_file(
                    buffer_url, token, media_type=mime_type, max_bytes=_relay_cap(record),
                )
            except Exception as e:
                err = _relay_failure(e)
                _log_by_answer(err, "Failed to fetch KB buffer for record %s: %s", record.id, str(e))
                raise err from e

        connector_id = record.connector_id
        connector_instance = await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value)
        if not connector_instance:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="The connector for this document no longer exists or was deleted. The document cannot be streamed.",
            )
        # A connector in memory is not asked again below, and a source being removed serves nothing.
        refuse_connector_state(connector_instance, loaded=True)

        connector_registry: ConnectorRegistry = request.app.state.connector_registry
        try:
            connector_obj = await _get_streaming_connector(
                container=container,
                connector_id=connector_id,
                connector_instance=connector_instance,
                connector_registry=connector_registry,
                graph_provider=graph_provider,
                user_id=token_user_id or "",
                org_id=effective_org_id,
                is_admin=True,
                logger=logger,
            )
        except HTTPException as e:
            # A connector that cannot start refuses every record, not this one: the indexer fails a 403 for good
            # but retries a 409 (as for a reconnect), so restoring the account's access recovers the record.
            if e.status_code != HttpStatusCode.FORBIDDEN.value:
                raise
            raise HTTPException(HttpStatusCode.CONFLICT.value, e.detail, headers=e.headers) from e

        with streaming_for_indexing(), account_scope(getattr(connector_obj, "rate_budget", None)):
            work = _unpadded_connector_stream(connector_obj, record, token_user_id)
            # Padding is spaces before the body: only for JSON blocks, never a file's bytes, and only for a caller that asked.
            if (
                allowPadding
                and getattr(connector_obj, "pads_slow_streams", False) is True
                and record.record_type in (RecordType.WEBPAGE, RecordType.DATASOURCE)
            ):
                return await pad_while_built(
                    request, work, connector_id=connector_id, record_id=record.id, logger=logger,
                )
            return await work

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Unexpected error in stream_record_internal: %s", str(e), exc_info=True)
        mapped = to_stream_error(e)
        if mapped.status_code != HttpStatusCode.INTERNAL_SERVER_ERROR.value:
            # A classified failure keeps its status so the indexing consumer
            # can tell "retry later" from "permanently failed".
            raise mapped from e
        # Unclassified: this endpoint is JWT-protected and internal-only, so
        # echo the underlying message rather than leaving the consumer with a
        # constant string that has no actionable cause.
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("open this file"),
        ) from e

@router.get(
    "/api/v1/index/{org_id}/{connector}/record/{record_id}",
    response_model=None,
    dependencies=[
        Depends(
            require_scopes(
                OAuthScopes.CONNECTOR_READ,
                service_scopes=(TokenScopes.CONNECTOR_SIGNED_URL,),
            )
        )
    ],
)
@inject
async def download_file(
    request: Request,
    org_id: str,
    record_id: str,
    connector: str,
    token: str,
    signed_url_handler: SignedUrlHandler = Depends(Provide[ConnectorAppContainer.signed_url_handler]),
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict | StreamingResponse | None:
    try:
        logger.info(f"Downloading file {record_id} with connector {connector}")
        # Verify signed URL using the handler

        payload = signed_url_handler.validate_token(
            token, required_claims={"purpose": SIGNED_URL_PURPOSE}
        )
        user_id = payload.user_id

        # The signed URL is not a credential on its own: a session caller must
        # be the user it was minted for and still pass the record ACL below.
        # Indexing service tokens carry no user and keep the org checks only.
        caller_org, caller_user, is_scoped = _caller_org_and_user(request)
        path_org = str(org_id or "").strip()
        if caller_org != path_org:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found"
            )
        if not is_scoped and caller_user != str(user_id or "").strip():
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found"
            )

        # Verify file_id matches the token
        if payload.record_id != record_id:
            logger.warning(
                f"""Token does not match requested file: {
                         payload.record_id} != {record_id}"""
            )
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value, detail="Token does not match requested file"
            )

        # Get org details to determine account type
        org = await get_org_or_503(graph_provider, org_id)
        if not org:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Organization not found")

        # Get record details
        record = await get_record_or_503(graph_provider, record_id)
        if not record:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")

        record_org = str(getattr(record, "org_id", "") or "").strip()
        if not record_org or record_org != str(org_id or "").strip():
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found"
            )
        token_org = str(payload.additional_claims.get("org_id") or "").strip()
        if token_org != record_org:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found"
            )

        version = _version_to_serve(record, None)
        if not is_scoped:
            await _authorize_link_read(graph_provider, record_org, user_id, record, version)

        connector_id = record.connector_id
        await refuse_hidden_demo_record(
            graph_provider, request.app.container.config_service(), org_id, user_id, connector_id
        )
        # Get connector instance to check scope and existence
        connector_instance = await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value)
        connector_type = connector_instance.get("type", None) if connector_instance else None
        if not connector_instance or connector_type is None:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="The connector for this record no longer exists or was deleted. The record cannot be streamed.",
            )

        return await _resolve_record_content_response(
            record=record,
            org_id=org_id,
            user_id=user_id,
            is_admin=False,
            convert_to=None,
            version=version,
            request=request,
            config_service=request.app.container.config_service(),
            graph_provider=graph_provider,
            every_link=is_scoped,
        )

    except HTTPException as e:
        # A 4xx is the link holder's to fix: keep its reason (the request line has only the status), but only our own
        # failure alerts.
        level = logging.ERROR if e.status_code >= HttpStatusCode.INTERNAL_SERVER_ERROR.value else logging.WARNING
        logger.log(level, "HTTPException: %s", str(e))
        raise e
    except Exception as e:
        err = to_stream_error(e)
        _log_by_answer(err, "Error downloading file: %s", str(e))
        raise err from e


async def _authorize_record_read(
    request: Request,
    record_id: str,
    version: int | None,
    *,
    graph_provider: IGraphDBProvider,
    config_service: ConfigurationService,
) -> tuple[Record, int | None, str, str]:
    """Every check a reader passes before a record's content: the record, the served version, org id and user id.

    One function for the stream and the download link, so a link is never issued where the stream would refuse.
    """
    # Use the already-authenticated user from the auth middleware
    user = request.state.user
    org_id = user.get("orgId")
    user_id = user.get("userId")

    org_task = get_org_or_503(graph_provider, org_id)
    record_task = get_record_or_503(graph_provider, record_id)
    org, record = await asyncio.gather(org_task, record_task)
    if not org:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Organization not found")
    if not record:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")

    # Same response as a missing record, so a caller cannot probe another org's record IDs.
    # A record with no org cannot be confined to one, so it is refused as well.
    if not record.org_id or record.org_id != org_id:
        logger.warning(
            "stream_record: org mismatch record=%s record_org=%r token_org=%s",
            record_id, record.org_id, org_id,
        )
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")

    # Permission check: Verify user has access to this record
    # This handles both KB-level and direct record permissions.
    # Of an artifact, the version served is one the reader may open: the one
    # asked for, or with none asked the newest they may open.
    # Called without FastAPI (internal callers, tests) the parameter is its `Query` default.
    version = version if isinstance(version, int) else None
    granted = await read_or_503(resolve_read_access(
        graph_provider, user_id=user_id, org_id=org_id, record=record,
        version=version, newest_readable=True,
    ))
    if granted is None:
        logger.warning(f"User {user_id} does not have access to record {record_id}")
        denied = HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")
        if is_chat_content(record):
            raise denied
        await _publication_raw_read(
            graph_provider, config_service, org_id, user_id, record_id, allow_full=True, denied=denied,
        )
    version = served_version(granted, version)
    if record.record_type == RecordType.ARTIFACT and granted:
        # A converted file is saved under the record's name: the one the reader is told.
        stored_name = record.record_name
        record.record_name = (granted.get("record") or {}).get("recordName") or stored_name
        # And as the type of the version served: the record's own is the newest one's.
        if version != (getattr(record, "version", None) or 1):
            entry = next((
                e for e in deserialize_artifact_versions(getattr(record, "versions", None))
                if e.get("registryVersion") == version
            ), {})
            # An entry from before types were kept: by the stored name's ending, which no version changes.
            record.mime_type = (
                entry.get("mimeType") or mimetypes.guess_type(stored_name or "")[0] or "application/octet-stream"
            )
    await refuse_hidden_demo_record(graph_provider, config_service, org_id, user_id, getattr(record, "connector_id", None))
    await refuse_outside_connection(request, graph_provider, org_id, user_id, record_id)
    await refuse_node_outside_family(user, graph_provider, record_id, READ)
    _refuse_artifact_not_served(record)
    return record, version, org_id, user_id


@router.get("/api/v1/stream/record/{record_id}", response_model=None, dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.KB_READ))])
@inject
async def stream_record(
    request: Request,
    record_id: str,
    convertTo: str = Query(None, description="Convert file to this format"),
    version: int | None = Query(None, ge=0, description="Registry version to pin the artifact's content to (ARTIFACT records only)"),
    *,
    textLayer: bool = Query(False, description="For viewing: a scanned PDF with the text layer OCR added, when one is kept for its current revision"),
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict | StreamingResponse | None:
    """
    Stream a record to the client.
    """
    try:
        logger.debug(f"Stream Record Start: {time.time()}")
        logger.debug(f"Convert To: {convertTo}")

        record, version, org_id, user_id = await _authorize_record_read(
            request, record_id, version, graph_provider=graph_provider, config_service=config_service,
        )
        is_admin = is_request_admin(request)
        return await _resolve_record_content_response(
            record=record,
            org_id=org_id,
            user_id=user_id,
            is_admin=is_admin,
            convert_to=convertTo,
            version=version,
            request=request,
            config_service=config_service,
            graph_provider=graph_provider,
            # A request that neither carries a validator nor says it wants one is served as it always was:
            # no storage version reads, no validator headers.
            emit_validators=wants_validators(request.headers),
            if_none_match=request.headers.get("if-none-match"),
            range_header=request.headers.get("range"),
            if_range=request.headers.get("if-range"),
            # Called without FastAPI the parameter is its `Query` default, which is truthy.
            text_layer=textLayer is True,
        )

    except HTTPException as e:
        _without_validators(e)
        raise
    except Exception as e:
        logger.error("Error streaming record: %s", str(e), exc_info=True)
        raise _without_validators(to_stream_error(e)) from e


_DOWNLOAD_LINK_TTL_SECONDS = 300
# Storage cuts a download name to 255 UTF-16 units with the extension; this only keeps the request and token small.
_DOWNLOAD_NAME_MAX_CHARS = 255


def _download_name(record: Record) -> str:
    """The name the file is saved under: the record's, trimmed and bounded. Empty when the record has none, and storage
    then names the attachment after the stored file."""
    return (record.record_name or "").strip()[:_DOWNLOAD_NAME_MAX_CHARS]


async def _require_stored_file(config_service: ConfigurationService, org_id: str, document_id: str) -> None:
    """On local storage, refuse a file the token link would not find here, where the app shows the error, rather than
    in a failed browser download. 404 for a file gone, as the stream answers it; 502 when storage cannot say."""
    try:
        info = await StorageDocuments(config_service, logger).info(org_id, document_id, verify=True)
    except StorageUploadError as e:
        raise internal_service_status(HttpStatusCode.BAD_GATEWAY.value) from e
    if info is None or info.is_deleted or info.object_missing:
        raise internal_service_status(HttpStatusCode.NOT_FOUND.value)
    # Not missing is not found: when its write clock is unavailable storage answers the row without reading the object.
    # Only a size read from the object (0 for an empty file) proves it is there.
    if info.object_size is None:
        raise internal_service_status(HttpStatusCode.BAD_GATEWAY.value)


def _stored_kb_upload(record: Record) -> bool:
    """A collection file kept in storage: the records the knowledge-base connector streams (``localKB.stream_record``)."""
    return (
        record.record_type != RecordType.ARTIFACT
        and record.connector_name == Connectors.KNOWLEDGE_BASE
        and record.origin == OriginTypes.UPLOAD
        and bool(record.external_record_id)
    )


@router.get("/api/v1/stream/record/{record_id}/download-link", response_model=None, dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.KB_READ))])
@inject
async def record_download_link(
    request: Request,
    record_id: str,
    version: int | None = Query(None, ge=0, description="Registry version, checked as the stream route checks it"),
    *,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service]),
) -> JSONResponse:
    """A link the browser can save the record's file from, after every check the stream route makes.

    ``url`` is a signed storage link (S3/Azure: an attachment named after the record, valid 300 s) or null. A stored
    collection file also names its storage document and file name, and ``localFile`` says whether it was checked on
    local storage, so the gateway can issue a local-storage link.
    Anything else answers ``{"url": null}``: the caller reads the stream route as before.
    """
    try:
        record, _served, org_id, _user_id = await _authorize_record_read(
            request, record_id, version, graph_provider=graph_provider, config_service=config_service,
        )
        _refuse_placeholder_content(record)
        no_store = {"Cache-Control": "no-store"}
        if not _stored_kb_upload(record):
            return JSONResponse({"url": None}, headers=no_store)
        connector_instance = await get_document_or_503(graph_provider, record.connector_id, CollectionNames.APPS.value)
        # As the stream: a link is never given where that would refuse.
        loaded = record.connector_id in getattr(request.app.container, "connectors_map", {})
        _refuse_file_read(connector_instance, org_id, loaded=loaded)

        from app.modules.transformers.blob_storage import (
            BlobStorage,
            StorageDocumentNotFoundError,
        )

        blob_storage = BlobStorage(logger, config_service)
        file_name = _download_name(record)
        url = None
        local = await blob_storage.storage_type() == "local"
        if local:
            await _require_stored_file(config_service, org_id, record.external_record_id)
        else:
            try:
                url = await blob_storage.get_download_url(
                    org_id, record.external_record_id,
                    file_name=file_name, expiration_seconds=_DOWNLOAD_LINK_TTL_SECONDS,
                )
            except StorageDocumentNotFoundError as e:
                # As the local check: the stream's 404, not a null link that sends the browser to a stream that fails.
                raise internal_service_status(HttpStatusCode.NOT_FOUND.value) from e
        return JSONResponse(
            # localFile: the file was checked on local storage here, the only answer a local token link may follow.
            {"url": url, "documentId": record.external_record_id, "fileName": file_name, "localFile": local},
            headers=no_store,
        )
    except HTTPException:
        raise
    except Exception as e:
        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="download_link", record_id=record_id)
        raise to_stream_error(e) from e


CONVERTIBLE_UPLOAD_EXTENSIONS = frozenset(
    {
        # Writer (word processing)
        "doc", "docx", "docm", "dot", "dotx", "odt", "ott", "fodt",
        "rtf", "txt", "wps", "wpd", "sxw",
        # Calc (spreadsheets)
        "xls", "xlsx", "xlsm", "xlt", "xltx", "ods", "ots", "fods",
        "csv", "tsv", "dif", "dbf", "sxc",
        # Impress (presentations)
        "ppt", "pptx", "pptm", "pps", "ppsx", "pot", "potx",
        "odp", "otp", "fodp", "sxi",
        # Draw (vector / diagrams)
        "odg", "otg", "fodg", "svg", "vsd", "vsdx", "pub", "cdr", "wmf", "emf",
    }
)

# Upload and converted PDF are moved through the filesystem in chunks of this size
# so neither is ever held in memory in full. 16 MiB keeps the per-chunk footprint
# small while avoiding a thread hop per megabyte on large files.
_CONVERT_CHUNK_BYTES = 16 * 1024 * 1024

CONVERT_BUFFER_PATH = "/api/v1/record/buffer/convert"
# The largest file converted for a preview, uploaded or a record's; an upload's request itself is refused a little above it, before it is stored.
CONVERT_MAX_UPLOAD_BYTES = env_int("CONVERT_MAX_UPLOAD_MB", 200) * 1024 * 1024

# Seconds to allow a single LibreOffice conversion before giving up. Env-configurable
# because large or complex documents can legitimately take longer than the default.
try:
    CONVERT_PDF_TIMEOUT_SECONDS = float(os.getenv("CONVERT_PDF_TIMEOUT_SECONDS", "60"))
except ValueError:
    CONVERT_PDF_TIMEOUT_SECONDS = 60.0


def _refuse_over_conversion_limit(size: int) -> None:
    if size > CONVERT_MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=HttpStatusCode.PAYLOAD_TOO_LARGE.value,
            detail=f"The file is larger than {CONVERT_MAX_UPLOAD_BYTES // (1024 * 1024)} MB, the most that is converted.",
        )


@router.post(CONVERT_BUFFER_PATH, dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
async def get_record_stream(request: Request, file: UploadFile = File(...)) -> StreamingResponse:
    request.query_params.get("from")
    to_format = request.query_params.get("to")

    if to_format == MimeTypes.PDF.value:
        try:
            extension = upload_extension(file.filename, CONVERTIBLE_UPLOAD_EXTENSIONS)
            if extension is None:
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail="Invalid filename or unsupported file type; expected one of: "
                    + ", ".join(sorted(CONVERTIBLE_UPLOAD_EXTENSIONS)),
                )
            # mkdtemp, not TemporaryDirectory: the PDF is streamed after this handler
            # returns, so the directory must outlive the function. It is removed by
            # file_iterator's finally on success, or by the except blocks on failure
            # or cancellation; the temp sweep removes one a killed process left.
            tmpdir = owned_mkdtemp(CONVERSION_PREFIX, pin_while_alive=False)
            try:
                # The client name never touches the filesystem; only its validated
                # extension survives so LibreOffice picks the right import filter.
                stem = uuid4().hex
                ppt_path = os.path.join(tmpdir, f"{stem}.{extension}")
                pdf_path = os.path.join(tmpdir, f"{stem}.pdf")
                if os.path.dirname(os.path.realpath(ppt_path)) != os.path.realpath(tmpdir):
                    raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="Invalid filename")
                # Stream the upload to disk in bounded chunks so a large upload is
                # never held in memory in full.
                size = 0
                with open(ppt_path, "wb") as f:
                    while chunk := await file.read(_CONVERT_CHUNK_BYTES):
                        size += len(chunk)
                        _refuse_over_conversion_limit(size)
                        await asyncio.to_thread(f.write, chunk)

                # A per-request profile stops concurrent conversions from colliding on
                # the shared default profile. libreoffice_to_pdf owns that profile.
                pdf_path = await libreoffice_to_pdf(
                    ppt_path, tmpdir, timeout=CONVERT_PDF_TIMEOUT_SECONDS
                )

                pdf_filename = f"{file.filename.rpartition('.')[0]}.pdf"

                # Stream the converted PDF from disk in bounded chunks so the whole
                # file is never held in memory, and drop tmpdir once the last chunk
                # is sent. Ownership of tmpdir passes to the iterator here.
                async def file_iterator() -> AsyncGenerator[bytes, None]:
                    try:
                        with open(pdf_path, "rb") as pdf_file:
                            while chunk := await asyncio.to_thread(pdf_file.read, _CONVERT_CHUNK_BYTES):
                                yield chunk
                    finally:
                        remove_owned(tmpdir)

                return create_stream_record_response(
                    file_iterator(),
                    filename=pdf_filename,
                    mime_type="application/pdf",
                    fallback_filename="converted_file.pdf"
                )

            except HTTPException:
                remove_owned(tmpdir)
                raise
            except FileNotFoundError as e:
                remove_owned(tmpdir)
                logger.error(str(e))
                raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=action_failed("open this file")) from e
            except Exception as e:
                remove_owned(tmpdir)
                logger.error(f"Conversion error: {str(e)}")
                raise HTTPException(
                    status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=action_failed("open this file")
                ) from e
            except BaseException:
                remove_owned(tmpdir)
                raise
        finally:
            await file.close()

    raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="Invalid conversion request")

async def convert_to_pdf(file_path: str, temp_dir: str) -> str:
    """Convert a file to PDF using LibreOffice."""
    return await libreoffice_to_pdf(
        file_path, temp_dir, timeout=CONVERT_PDF_TIMEOUT_SECONDS
    )


async def convert_buffer_to_pdf_stream(
    buffer: StreamingResponse | Response | bytes | io.IOBase,
    record_name: str,
    file_extension: str | None = None,
    *,
    record_id: str | None = None,
) -> StreamingResponse:
    """
    Convert a file buffer to PDF and return as a streaming response.

    Args:
        buffer: The file buffer (StreamingResponse, Response, bytes, or file-like object)
        record_name: Name of the record/file
        file_extension: Optional file extension

    Returns:
        StreamingResponse containing the converted PDF

    Raises:
        HTTPException: If conversion fails
    """
    _refuse_epub_pdf_preview(file_extension)
    with tempfile.TemporaryDirectory() as temp_dir:
        # The record's name never reaches the filesystem: one near the 255-byte limit
        # leaves LibreOffice no room to write its output.
        name_extension = Path(record_name).suffix.lower().lstrip(".") if record_name else ""
        normalized_extension = (file_extension or "").lower().lstrip(".")
        if name_extension not in _PDF_CONVERTIBLE_EXTENSIONS and normalized_extension:
            name_extension = normalized_extension
        temp_file_path = safe_conversion_input(temp_dir, name_extension)

        # Write buffer content to temporary file
        with open(temp_file_path, "wb") as f:
            size = 0

            async def write(chunk: bytes) -> None:
                nonlocal size
                size += len(chunk)
                _refuse_over_conversion_limit(size)
                await asyncio.to_thread(f.write, chunk)

            if isinstance(buffer, StreamingResponse):
                try:
                    async for chunk in buffer.body_iterator:
                        await write(chunk)
                except HTTPException:
                    await _discard(buffer)  # the rest of a file over the limit is not downloaded
                    raise
            elif isinstance(buffer, Response):
                body_content = buffer.body
                if not body_content:
                    raise HTTPException(
                        status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                        detail="Response object has no body content"
                    )
                if callable(body_content):
                    body_content = body_content()
                if not isinstance(body_content, bytes):
                    logger.error("record_preview_conversion.bad_body record_id=%s body_type=%s", record_id, type(body_content).__name__)
                    raise HTTPException(
                        status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                        detail=action_failed("open this file")
                    )
                await write(body_content)
            elif hasattr(buffer, 'read'):
                while True:
                    chunk = await asyncio.to_thread(buffer.read, 8192)
                    if not chunk:
                        break
                    await write(chunk)
            elif isinstance(buffer, bytes):
                await write(buffer)
            else:
                logger.error("record_preview_conversion.bad_buffer record_id=%s buffer_type=%s", record_id, type(buffer).__name__)
                raise HTTPException(
                    status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                    detail=action_failed("open this file")
                )

        # Convert to PDF. One event per converter run: the server-side count of conversions.
        try:
            pdf_path = await convert_to_pdf(temp_file_path, temp_dir)
        except Exception:
            logger.info("record_preview_conversion record_id=%s variant=pdf outcome=failed", record_id)
            raise
        logger.info("record_preview_conversion record_id=%s variant=pdf outcome=ok", record_id)

        # Handle case where LibreOffice may have renamed the file
        if not os.path.exists(pdf_path):
            pdf_files = [f for f in os.listdir(temp_dir) if f.endswith('.pdf')]
            if pdf_files:
                pdf_path = os.path.join(temp_dir, pdf_files[0])
            else:
                raise HTTPException(
                    status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                    detail="PDF conversion failed - output file not found"
                )

        # Read PDF into memory before temp directory cleanup
        with open(pdf_path, "rb") as pdf_file:
            pdf_content = await asyncio.to_thread(pdf_file.read)

        # Create streaming iterator
        pdf_filename = f"{Path(record_name).stem}.pdf" if record_name else "converted_file.pdf"

        async def pdf_file_iterator() -> AsyncGenerator[bytes, None]:
            chunk_size = 8192
            for i in range(0, len(pdf_content), chunk_size):
                yield pdf_content[i:i + chunk_size]

        return create_stream_record_response(
            pdf_file_iterator(),
            filename=pdf_filename,
            mime_type="application/pdf",
            fallback_filename="converted_file.pdf"
        )

async def _stage_states_of(graph_provider: IGraphDBProvider, record: object) -> list[dict[str, Any]]:
    """Pipeline stage states for the record's current revision; empty when it has none yet."""
    if not isinstance(record, dict):
        return []
    doc = cast("dict[str, object]", record)
    vrid, rev = doc.get("virtualRecordId"), doc.get("contentRev")
    if not (isinstance(vrid, str) and vrid and isinstance(rev, str) and rev):
        return []
    try:
        summaries = await stage_summaries(graph_provider, vrid, rev)
    except Exception:
        # Stage detail is diagnostics; the record itself is still worth returning.
        logging.getLogger(__name__).warning("Could not read stage states for revision %s:%s", vrid, rev, exc_info=True)
        return []
    return [s.model_dump(mode="json", by_alias=True) for s in summaries]


async def _refuse_connector_state_for_open(graph_provider: IGraphDBProvider, doc: dict[str, Any] | None, org_id: str) -> None:
    """The details call of a content open: the stream route's connector refusals, loaded or not.

    Only connector-sourced records are checked. Artifacts and storage-backed records are served
    from blob storage and have no connector state to refuse.
    """
    if not doc or doc.get("origin") != "CONNECTOR":
        return
    if doc.get("recordType") == RecordType.ARTIFACT.value or doc.get("connectorName") in (
        Connectors.ATTACHMENTS.value, Connectors.CODING_SANDBOX.value,
    ):
        return
    connector_instance = await get_document_or_503(graph_provider, doc.get("connectorId"), CollectionNames.APPS.value)
    _refuse_file_read(connector_instance, org_id)  # as the stream, so the two agree


# Required and nullable in GetRecordByIdResponseSchema. Neo4j stores no null property, so a
# record without a value (a ticket's size) comes back without the key and the SDKs reject the 200.
RECORD_FIELDS_ANSWERED_AS_NULL = (
    "isVLMOcrProcessed", "mimeType", "sizeInBytes", "webUrl", "fileRecord", "mailRecord", "ticketRecord",
)


#: A record's details are read with either scope of its family: a collection's writer reads what it changes.
_RECORD_DETAILS_SCOPES = {**READ, KB: (OAuthScopes.KB_READ.value, OAuthScopes.KB_WRITE.value)}


# Node's record update (kb:write) reads the record here first.
@router.get("/api/v1/records/{record_id}", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.KB_READ, OAuthScopes.KB_WRITE))])
async def get_record_by_id(
    record_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    x_record_content_open: str | None = Header(None, alias="X-Record-Content-Open"),
) -> dict | None:
    """
    Check if the current user has access to a specific record
    """
    try:
        container = request.app.container
        logger = container.logger()
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")

        # Of an artifact, the record is told as of the newest version the reader may open, as the stream serves it.
        has_access = await read_or_503(resolve_read_access(
            graph_provider, user_id=user_id, org_id=org_id, record=record_id, newest_readable=True,
        ))
        logger.debug(f"🚀 has_access: {has_access}")
        doc = await get_document_or_503(graph_provider, record_id, CollectionNames.RECORDS.value)
        if not has_access:
            denied = HTTPException(status_code=404, detail="You do not have access to this record")
            if is_chat_content(doc):
                raise denied
            await _publication_raw_read(
                graph_provider, container.config_service(), org_id, user_id, record_id, allow_full=True, denied=denied,
            )
        served = has_access.pop(SERVED_VERSION, None) if has_access else None
        await refuse_hidden_demo_record(
            graph_provider, container.config_service(), org_id, user_id, (doc or {}).get("connectorId")
        )
        # A connected app's limit holds for a published record too: it names what the app may see.
        await refuse_outside_connection(request, graph_provider, org_id, user_id, record_id)
        await refuse_node_outside_family(request.state.user, graph_provider, record_id, _RECORD_DETAILS_SCOPES)
        if x_record_content_open == "1":
            await _refuse_connector_state_for_open(graph_provider, doc, org_id)
        if doc:
            # Admitted (a grant or a publication) and inside the connection's limit: a record opened while its version time is
            # still owed is read first by its connector's next run.
            await note_version_time_demand([doc])
        if not has_access:
            published = await _published_record_details(record_id, doc)
            await hide_record_parents_from_reader(graph_provider, org_id, user_id, published)
            return published
        # The reader's own answer first: the limit then narrows it, and never sees a parent it did not judge.
        await hide_record_parents_from_reader(
            graph_provider, org_id, user_id, has_access, containers=("knowledgeBase", "folder"),
        )
        await hide_record_parents_outside_connection(
            request, graph_provider, org_id, user_id, has_access, containers=("knowledgeBase", "folder"),
        )
        hide_source_paths(request, has_access, (doc or {}).get("connectorId"))
        record: object = cast("dict[str, object]", has_access).get("record")
        if isinstance(record, dict):
            if isinstance(served, int):
                record = await _record_as_of(graph_provider, record, served)
            has_access["record"] = {**dict.fromkeys(RECORD_FIELDS_ANSWERED_AS_NULL), **(await shown_api_record(record))}
        has_access["stageStates"] = await _stage_states_of(graph_provider, record)
        return has_access
    except HTTPException:
        raise
    except Exception as e:
        raise_if_unavailable(e)
        raise HTTPException(status_code=500, detail="Failed to check record access") from e

@router.get(
    "/api/v1/records/{record_id}/content",
    dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))],
)
async def get_record_content(
    record_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict:
    """
    Fetch the full parsed content and metadata of a record, with permission scoping.
    """
    container = request.app.container
    logger = container.logger()
    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")

    try:
        doc = await get_document_or_503(graph_provider, record_id, CollectionNames.RECORDS.value)
        if doc is None:
            accessible: set[str] = set()
        elif is_chat_content(doc):
            # A chat attachment or artifact is the edition's to grant (a shared chat's member
            # reads one the graph gives them nothing on), as every other read of it is.
            granted = await read_or_503(can_read_record(graph_provider, user_id=user_id, org_id=org_id, record=doc))
            accessible = {record_id} if granted else set()
        else:
            # The one own-access check, `check_access` as the agent's fetch_record runs it; the fetch below reuses
            # its answer.
            accessible = await accessible_node_ids(graph_provider, {record_id}, user_id, org_id, opening=True)
        if record_id not in accessible:
            denied = HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")
            if is_chat_content(doc):
                raise denied
            # Without own access, a live `full` publication may still disclose the record (P2.13).
            await _publication_raw_read(
                graph_provider, container.config_service(), org_id, user_id, record_id, allow_full=True, denied=denied,
            )
        await refuse_hidden_demo_record(
            graph_provider, container.config_service(), org_id, user_id, (doc or {}).get("connectorId")
        )
        await refuse_outside_connection(request, graph_provider, org_id, user_id, record_id)
        await refuse_node_outside_family(request.state.user, graph_provider, record_id, READ)
    except HTTPException:
        raise
    except PermissionVerificationUnavailableError as e:  # the access check could not be made: the record routes' 503
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=DATABASE_UNREACHABLE, headers={"Retry-After": "5"},
        ) from e
    except Exception as e:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to check record access") from e

    try:
        result = await _fetch_multiple_records_impl(
            record_ids=[record_id],
            virtual_record_id_to_result={},
            graph_provider=graph_provider,
            org_id=org_id,
            user_id=user_id,
            connection_sources=connection_limit(request.state.user),
            accessible=accessible,
            parse_now=ParseNow(
                container.config_service(), logger, container.messaging_producer, await optional_redis(container.config_service(), logger),
            ),
        )
    except Exception as e:
        logger.error(f"Error fetching record content for {record_id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to fetch record content") from e

    if not result.get("ok") or not result.get("records"):
        # The caller passed the access check above, so a record that exists
        # but has no indexed content is described rather than reported as
        # missing: "No record found" reads as "does not exist".
        unindexed = (result.get("not_indexed_records") or {}).get(record_id)
        if unindexed:
            preparing = unindexed.get("preparing")
            body = {"content": f"{unindexed['context']}\n\n{not_indexed_note(unindexed['status'], preparing=preparing, waited=unindexed.get('waited'))}"}
            return {**body, "preparing": True} if preparing == "waiting" else body
        refuse_failed_record_read(result, record_id)
        return {"content": "No record found"}

    try:
        content = record_to_text(result["records"][0])
    except Exception as e:
        logger.error(f"Error formatting record content for {record_id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to format record content") from e

    if len(content) > FETCH_MAX_CHARS:
        total = len(content)
        notice = (
            "\n[Content truncated: showed {shown} of {total} characters. "
            "Request the record again with startBlock and maxChars to read it in parts.]\n"
        )
        # The notice counts toward the cap; it is longest with the cap itself as `shown`.
        shown = FETCH_MAX_CHARS - len(notice.format(shown=FETCH_MAX_CHARS, total=total))
        content = content[:shown] + notice.format(shown=shown, total=total)
        return {"content": content, "truncated": True, "totalChars": total}
    return {"content": content}


async def _knowledge_graph_context(
    request: Request,
    graph_provider: IGraphDBProvider,
) -> tuple[str, str, str, ConnectorCatalog]:
    """Resolve (user_id, org_id, user_key, catalog) for the knowledge-graph endpoints.

    The catalog is built from a fresh dict per request: ConnectorCatalog.build
    caches into the dict it is given, so a shared one would serve one user's
    connectors to another. An empty dict carries no agent scope, so build()
    falls through to the user-scoped get_knowledge_hub_filter_options path.
    """
    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")

    user = await get_user_or_503(graph_provider, user_id)

    user_key = (user.get("_key") or user.get("id")) if user else None
    if not user_key:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="User not found")

    catalog = await await_or_503(ConnectorCatalog.build(
        {},
        graph_provider=graph_provider,
        user_key=user_key,
        org_id=org_id,
        raise_on_error=True,
    ))
    return user_id, org_id, user_key, catalog


@router.get(
    "/api/v1/knowledge-graph/navigate",
    dependencies=[Depends(require_scopes(OAuthScopes.KB_READ, OAuthScopes.CONNECTOR_READ))],
)
async def knowledge_graph_navigate(
    request: Request,
    node_id: str | None = Query(
        None,
        description=(
            "App / record group / record / folder id to open. Omit for the root "
            "listing of connected apps. A URL or issue key (e.g. PA-1787) is "
            "resolved to its record id first."
        ),
    ),
    page: int = Query(1, ge=1, description="Page number (1-based)."),
    limit: int = Query(50, ge=50, le=200, description="Children per page."),
    depth: int = Query(
        1,
        ge=1,
        le=3,
        description="Levels of descendants returned in one call, flattened with a level per row.",
    ),
    node_types: list[str] | None = Query(
        None,
        description="Repeat per type to filter children: recordGroup, record, folder.",
    ),
    created_after: str | None = Query(None, description="ISO 8601 date or datetime with a timezone offset."),
    created_before: str | None = Query(None, description="ISO 8601 date or datetime with a timezone offset."),
    modified_after: str | None = Query(None, description="ISO 8601 date or datetime with a timezone offset."),
    modified_before: str | None = Query(None, description="ISO 8601 date or datetime with a timezone offset."),
    cursor: str | None = Query(
        None,
        min_length=1,
        max_length=4096,
        description="A previous page's `pagination.next_cursor`; it chooses the page and its filters, and `page` is ignored.",
    ),
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict:
    """
    Walk the knowledge graph hierarchy: App -> RecordGroup -> Record -> Child.

    HTTP counterpart of the agent's knowledgegraph__navigate tool — same
    normalisation, same underlying GraphNavigator call, and the same rendered
    view in `text` alongside the structured fields.
    """
    container = request.app.container
    logger = container.logger()

    # Same parser knowledgegraph__search and navigate() use: rejects
    # timezone-naive datetimes, inverted ranges, and a future created_after.
    time_range, time_error = parse_time_range(
        created_after=created_after,
        created_before=created_before,
        modified_after=modified_after,
        modified_before=modified_before,
    )
    if time_error is not None:
        try:
            detail = json.loads(time_error).get("message", time_error)
        except (json.JSONDecodeError, AttributeError):
            detail = time_error
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=detail)
    created_at, updated_at = time_range_to_kh_filters(time_range)

    user_id, org_id, user_key, catalog = await _knowledge_graph_context(request, graph_provider)
    connector_ids = catalog.connector_ids()

    node_id = node_id.strip() if node_id else None
    if node_id and (_is_url(node_id) or _BARE_ISSUE_KEY.match(node_id)):
        resolver = RecordResolver(
            graph_provider=graph_provider,
            catalog=catalog,
            org_id=org_id,
            user_id=user_id,
            user_key=user_key,
            folder_mime_types=FOLDER_MIME_TYPES,
            agent_connector_ids=connector_ids,
        )
        resolved = await resolver.resolve_many([node_id])
        if resolved.matches:
            node_id = resolved.matches[0].id
    if node_id:
        await refuse_outside_connection(request, graph_provider, org_id, user_id, node_id)
    # Inside an admitted node every row is inside too; the root spans every
    # app, so it is bounded before paging, or a page could come back empty.
    root_apps = None
    limit_sources = connection_limit(request.state.user)
    if node_id is None and root_lists_what_the_limit_names(limit_sources):
        if cursor:
            # This root is listed whole and paged by number: it hands out no cursor, so none is from it.
            raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="Invalid cursor: issued for a different listing")
        view = await _named_root_view(
            request, graph_provider, org_id, user_id, page=page, limit=limit, node_types=node_types,
            created_at=created_at, updated_at=updated_at,
        )
        return {**view.model_dump(), "text": render_navigation_view(view, page)}
    if node_id is None and limit_sources is not None:
        # The catalog leaves collections out, so the apps the limit names are
        # candidates too; the access check keeps only those the user reaches.
        candidates = list(dict.fromkeys([*connector_ids, *(limit_sources.get("apps") or ())]))
        outside_apps = await ids_outside_connection(request, graph_provider, org_id, user_id, candidates)
        root_apps = [app_id for app_id in candidates if app_id not in outside_apps]
        if not root_apps:
            view = NavigationView(
                current=None, breadcrumbs=[], rows=[], related=[], pagination=None,
                web_url=None, indexing_status=None, connector=None,
            )
            return {**view.model_dump(), "text": render_navigation_view(view, page)}

    navigator = GraphNavigator(
        graph_provider=graph_provider,
        user_id=user_id,
        user_key=user_key,
        org_id=org_id,
        config_service=resolve_config_service(request.app.container, org_id),
    )

    async def inside_connection(ids: list[str]) -> set[str]:
        return set(ids) - await ids_outside_connection(request, graph_provider, org_id, user_id, ids)

    try:
        view = await navigator.navigate(
            node_id=node_id,
            name_filter=None,
            page=page,
            limit=limit,
            connector_ids=root_apps,
            record_group_ids=None,
            depth=depth,
            created_at=created_at,
            updated_at=updated_at,
            node_types=node_types,
            app_names={c.id: c.name for c in catalog.connectors},
            cursor=cursor,
            thread_within=inside_connection,
            # The root lists collections and connectors together: a token whose scopes name one family is listed,
            # paged and counted from that family's apps alone. Below the root every row is of the node's family.
            origins=origins_for_family(request.state.user, READ) if node_id is None else None,
        )
    except (SecretUnavailable, HTTPException):  # HTTPException: ``inside_connection`` could not be answered
        raise
    except ListingFailedError as e:
        logger.warning("Knowledge graph listing failed for node_id=%s: %s", node_id, e)
        raise HTTPException(
            status_code=e.status_code or HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=str(e),  # user-written message
        ) from e
    except Exception as e:
        logger.error(f"Error navigating knowledge graph for node_id={node_id}: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to navigate knowledge graph",
        ) from e

    if node_id and view.current is not None:
        # Asked only of a node the caller could open: one they cannot answers as missing, whatever its family.
        await refuse_node_outside_family(request.state.user, graph_provider, node_id, READ)
    shown = [row.id for row in [*view.rows, *view.related, *view.breadcrumbs]]
    outside = await ids_outside_connection(request, graph_provider, org_id, user_id, shown)
    # The root lists collections and connectors together, and a record links to others of either: each row is shown only
    # to a token whose scopes name its family.
    outside |= await ids_outside_family(request.state.user, graph_provider, shown, READ)
    if outside:
        view.rows = [row for row in view.rows if row.id not in outside]
        view.related = [row for row in view.related if row.id not in outside]
        view.breadcrumbs = [crumb for crumb in view.breadcrumbs if crumb.id not in outside]
    await keep_context_blocks_inside_connection(
        [(view.current.id if view.current else None, view)], graph_provider, user_id, org_id, limit_sources,
    )
    await keep_row_summaries_inside_connection(
        [*view.rows, *view.related], graph_provider, user_id, org_id, limit_sources,
    )

    return {**view.model_dump(), "text": render_navigation_view(view, 2 if cursor else page)}


def _in_range(value: int | None, bounds: dict[str, int | None] | None) -> bool:
    if not bounds:
        return True
    if value is None:
        return False
    return (bounds.get("gte") is None or value >= bounds["gte"]) and (bounds.get("lte") is None or value <= bounds["lte"])


async def _named_root_view(
    request: Request,
    graph_provider: IGraphDBProvider,
    org_id: str,
    user_id: str,
    *,
    page: int,
    limit: int,
    node_types: list[str] | None,
    created_at: dict[str, int | None] | None,
    updated_at: dict[str, int | None] | None,
) -> NavigationView:
    """The root of a connection limited below app level: what its limit names
    that the user can read, apps included, the items it opens from. The usual
    root, every record of the apps wholly inside the limit, leaves out the
    folders and files it names."""
    named = await named_inside_connection(request, graph_provider, org_id, user_id)
    await learn_app_types(graph_provider, [node.doc.get("connectorId") for node in named])
    rows = [
        NodeRow(
            id=node.id,
            name=node.name,
            node_type=node.node_type,
            sub_type=node.doc.get("recordType") or node.doc.get("groupType") or node.doc.get("connectorName")
            or node.doc.get("type"),
            is_record=node.node_type in ("record", "folder"),
            has_children=node.node_type != "record",
            detail=None,
            web_url=answered_link(
                node.doc.get("webUrl"), node.doc.get("hideWeburl"), node.doc.get("connectorName"), node.id,
                connector_id=node.doc.get("connectorId"), is_record=node.node_type in ("record", "folder"),
            ),
            indexing_status=node.doc.get("indexingStatus"),
            source_created_at=node.created_at,
            source_modified_at=node.updated_at,
        )
        for node in named
        if (not node_types or node.node_type in node_types)
        and _in_range(node.created_at, created_at) and _in_range(node.updated_at, updated_at)
    ]
    # Before paging, so the page, its total and has_next count only what a token of one family may see.
    hidden = await ids_outside_family(request.state.user, graph_provider, [row.id for row in rows], READ)
    rows = [row for row in rows if row.id not in hidden]
    start = (page - 1) * limit
    return NavigationView(
        current=None, breadcrumbs=[], rows=rows[start:start + limit], related=[],
        pagination=PaginationInfo(
            page=page, limit=limit, total=len(rows), has_next=start + limit < len(rows), has_prev=page > 1,
        ),
        web_url=None, indexing_status=None, connector=None,
    )


@router.get(
    "/api/v1/knowledge-graph/lookup",
    dependencies=[Depends(require_scopes(OAuthScopes.KB_READ, OAuthScopes.CONNECTOR_READ))],
)
async def knowledge_graph_lookup(
    request: Request,
    identifiers: list[str] = Query(
        ...,
        description=(
            "Repeat per identifier: a URL, an issue key (e.g. PA-1787), or a bare "
            "external system id. Maximum 10."
        ),
    ),
    connector_name: str | None = Query(
        None,
        description=(
            "Connector hint (e.g. JIRA, CONFLUENCE, GOOGLE_DRIVE) that prioritises "
            "resolution order. Cannot widen beyond accessible connectors."
        ),
    ),
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict:
    """
    Resolve URLs, issue keys, or external IDs to Record IDs.

    HTTP counterpart of the agent's knowledgegraph__lookup_record tool.
    Resolution spans every connector the caller can access. Zero matches is a
    200 with an empty `matches` and the inputs echoed in
    `not_found_identifiers` — not-found and no-access are deliberately
    indistinguishable.
    """
    container = request.app.container
    logger = container.logger()

    idents = [i.strip() for i in identifiers if i and i.strip()]
    if not idents:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="At least one non-blank identifier is required",
        )
    if len(idents) > MAX_LOOKUP_IDENTIFIERS:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"At most {MAX_LOOKUP_IDENTIFIERS} identifiers per request",
        )

    user_id, org_id, user_key, catalog = await _knowledge_graph_context(request, graph_provider)

    if catalog.is_empty():
        # No accessible connectors — skip a resolution pass that cannot match.
        return {
            "matches": [],
            "ambiguous": False,
            "not_found_identifiers": idents,
            "searched_connectors": {},
            "text": "Not found or no access.",
        }

    resolver = RecordResolver(
        graph_provider=graph_provider,
        catalog=catalog,
        org_id=org_id,
        user_id=user_id,
        user_key=user_key,
        folder_mime_types=FOLDER_MIME_TYPES,
        agent_connector_ids=catalog.connector_ids(),
        connector_name_hint=connector_name,
    )

    try:
        result = await resolver.resolve_many(idents)
    except Exception as e:
        logger.error(f"Error resolving {len(idents)} identifiers: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to resolve identifiers",
        ) from e

    matched = [match.id for match in result.matches]
    outside = await ids_outside_connection(request, graph_provider, org_id, user_id, matched)
    outside |= await ids_outside_family(request.state.user, graph_provider, matched, READ)
    if outside:
        # Answers like a record the user cannot see: not-found and no-access stay alike.
        hidden = [match for match in result.matches if match.id in outside]
        result.matches = [match for match in result.matches if match.id not in outside]
        result.not_found_identifiers = list(dict.fromkeys(
            [*result.not_found_identifiers, *(match.identifier_used for match in hidden)]
        ))
        result.ambiguous = result.ambiguous and len(result.matches) > 1
    await keep_context_blocks_inside_connection(
        [(match.id, match) for match in result.matches], graph_provider, user_id, org_id,
        connection_limit(request.state.user),
    )

    return {**result.model_dump(), "text": render_lookup_result(result)}


@router.delete(
    "/api/v1/records/{record_id}",
    dependencies=[
        Depends(require_scopes(OAuthScopes.CONNECTOR_DELETE, OAuthScopes.KB_DELETE)),
        Depends(keep_path_inside_connection),
    ],
)
async def delete_record(
    record_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    kafka_service: KafkaService = Depends(get_kafka_service),
) -> dict:
    """
    Delete a specific record with permission validation
    """
    try:
        container = request.app.container
        logger = container.logger()
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated",
            )
        logger.info(f"🗑️ Attempting to delete record {record_id}")

        has_access = await check_record_access_or_503(graph_provider, user_id, org_id, record_id)
        if not has_access:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="You do not have access to this record",
            )

        record = has_access.get("record") or {}
        # The provider's delete refuses another org's record, but only after the
        # file removal below is published; a record known to be foreign stops here.
        if record.get("orgId") not in (None, org_id):
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Record not found")

        # Only uploads are role-checked by the providers, and a synced record deleted here
        # would return on the next sync, so those are removed at the source instead.
        if (
            record.get("origin") != OriginTypes.UPLOAD.value
            and record.get("connectorName") != Connectors.KNOWLEDGE_BASE.value
        ):
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only files uploaded to a knowledge base can be deleted here. To remove a record "
                "synced from a connector, delete the item in the source app or remove the connector.",
            )

        # A collection delete is permanent: the trash only holds what a connector's source deleted.
        # A refused delete schedules nothing: its record stays, so the removal would be retried for a day. It ends here,
        # so a role given a moment later cannot let the delete go on with no removal scheduled.
        await _require_upload_delete_role(graph_provider, record_id, user_id, org_id)
        await _schedule_upload_removal(
            graph_provider, kafka_service, container.config_service(), logger, record_id, org_id,
        )

        result = await graph_provider.delete_record(
            record_id=record_id,
            user_id=user_id,
            org_id=org_id,
            soft_delete=False,
        )
        if result["success"]:
            # a structural write made outside the transaction store: move the connector's structure generation (never fails the
            # request, the delete is done; a connector it cannot record is marked unsafe, and one it cannot mark is logged at error)
            # a KB is an app whose records carry its id as their connector, so the KB the access check found is the last resort
            kb = has_access.get("knowledgeBase") or {}
            await note_structure_change(graph_provider, result.get("connectorId") or record.get("connectorId") or kb.get("id"), logger)

        if result["success"]:
            # Publish deletion event. The graph deletion above has already
            # committed, so a publish failure here cannot be undone by failing
            # the request — that would misreport an already-completed deletion.
            # Retry transient broker hiccups, then flag (rather than silently
            # swallow) a failure so the caller knows vector cleanup is pending.
            unpublished_record_ids: list[str] = []
            event_data = result.get("eventData")
            payloads = []
            if isinstance(event_data, dict):
                payloads = event_data.get("payloads") or [event_data.get("payload")]
                payloads = [p for p in payloads if p]
            has_valid_event_data = (
                bool(payloads)
                and event_data.get("eventType")
                and event_data.get("topic")
            )
            if event_data and not has_valid_event_data:
                logger.error(
                    f"❌ Malformed eventData for record {record_id}, skipping publish: {event_data!r}"
                )
                unpublished_record_ids.append(record_id)
            elif has_valid_event_data:
                timestamp = get_epoch_timestamp_in_ms()
                # A folder's contents and an email's attachments have vectors of their own.
                for payload in payloads:
                    event = {
                        "eventType": event_data["eventType"],
                        "timestamp": timestamp,
                        "payload": payload,
                    }
                    deleted_id = payload.get("recordId") or record_id
                    async def publish(event: dict = event) -> None:
                        if await kafka_service.publish_event(event_data["topic"], event) is False:
                            raise RuntimeError("the message broker did not accept the event")

                    try:
                        await retry_async(
                            publish,
                            logger=logger,
                            description=f"publish {event_data['eventType']} event for record {deleted_id}",
                        )
                        logger.debug(f"✅ Published {event_data['eventType']} event for record {deleted_id}")
                    except Exception as e:
                        logger.error(
                            f"❌ Giving up publishing deletion event for record {deleted_id} "
                            f"after retries; embeddings are orphaned until reconciliation: {str(e)}"
                        )
                        unpublished_record_ids.append(deleted_id)

            # deleteRecord takes the title point only of a record that has a virtual record; one never indexed (failed or empty) has
            # none, and its title point would otherwise stay until the entity sweep.
            if record_id not in {p.get("recordId") for p in payloads}:
                await _publish_title_deletes(
                    kafka_service,
                    org_id=result.get("orgId") or org_id,
                    connector_id=result.get("connectorId") or record.get("connectorId"),
                    record_ids=[record_id],
                    logger=logger,
                )

            # This route deletes directly, bypassing the processor's cascade
            # path, so it owns its own cache invalidation.
            if result.get("isKb") and result.get("connectorId"):
                await notify_kb_records_changed(result["connectorId"], result.get("orgId"))

            logger.info(f"✅ Successfully deleted record {record_id}")
            response = {
                "success": True,
                "message": f"Record {record_id} deleted successfully",
                "recordId": record_id,
                "connector": result.get("connector"),
                "timestamp": result.get("timestamp")
            }
            if unpublished_record_ids:
                response["vectorCleanupPending"] = True
                response["vectorCleanupFailedRecordIds"] = unpublished_record_ids
            return response
        else:
            logger.error("❌ Failed to delete record %s: %s", record_id, result.get("reason"))
            status_code, detail = provider_failure(result, "delete this file")
            raise HTTPException(status_code=status_code, detail=detail)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Error deleting record {record_id}: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=action_failed("delete this file")
        ) from e


async def _publish_title_deletes(
    kafka_service: KafkaService,
    *,
    org_id: str,
    connector_id: str | None,
    record_ids: list[str],
    logger: logging.Logger,
) -> None:
    """Take the title points of records just moved to the trash or deleted, so they are not found by name.

    Never raises: the records are already in the trash. The consumer re-reads each record and deletes
    the point only when it is gone or trashed, so a late or repeated message is harmless; a lost one
    is left to the entity index sweep.
    """
    if not record_ids:
        return
    try:
        now = get_epoch_timestamp_in_ms()
        events = [
            build_record_title_message(
                org_id=org_id,
                record_id=rid,
                record_name=None,
                connector_id=connector_id,
                record_group_id=None,
                event_type=record_titles.DELETE,
                timestamp=now,
            )
            for rid in dict.fromkeys(record_ids)
        ]
        acked = await kafka_service.publish_events(Topic.RECORD_TITLE_EVENTS.value, events)
        refused = sum(1 for ok in acked if not ok)
        if refused:
            logger.warning("%d of %d record title delete(s) were not accepted by the broker", refused, len(events))
    except Exception as e:
        logger.warning("Record title deletes were not published (%s); the entity index sweep removes them", e)


async def _require_upload_delete_role(
    graph_provider: IGraphDBProvider, record_id: str, user_id: str, org_id: str
) -> None:
    """Refuse, as ``delete_record`` does, a user who is not OWNER or WRITER of this upload's knowledge base."""
    kb = await await_or_503(graph_provider._get_kb_context_for_record(record_id))
    if not kb:
        # A failed read can also answer None. Going on could then delete the record with no removal scheduled for its
        # file, so the provider's own refusal is given here.
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value,
            detail=f"Knowledge base context not found for record {record_id}",
        )
    user = await get_user_or_503(graph_provider, user_id, org_id=org_id)
    if not user:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=f"User not found: {user_id}")
    role = await await_or_503(
        graph_provider.get_user_kb_permission(kb.get("kb_id"), user.get("id") or user.get("_key"), org_id=org_id)
    )
    if role not in ("OWNER", "WRITER"):
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value, detail="User lacks permission to delete records",
        )


async def _schedule_upload_removal(
    graph_provider: IGraphDBProvider,
    kafka_service: KafkaService,
    config_service: ConfigurationService,
    logger: logging.Logger,
    record_id: str,
    org_id: str,
) -> None:
    """Save and publish the removal of an uploaded file (and anything it contains) before its record goes.

    After the graph delete nothing points at the file, so it is saved as owed
    first (``owed_files``). The consumer purges only files no record lists any more and
    retries while the record is still there. Raises a 503 when the removal
    cannot be scheduled; nothing has been deleted then.
    """
    try:
        record = await graph_provider.get_document(
            record_id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        connector_id = (record or {}).get("connectorId")
        if not connector_id or (record or {}).get("origin") != OriginTypes.UPLOAD.value:
            return
        files = await graph_provider.get_uploaded_document_ids(
            connector_id, under_record_ids=[record_id]
        )

        async def send(event: dict) -> None:
            async def publish() -> None:
                if await kafka_service.publish_event("record-events", event) is False:
                    raise RuntimeError("the message broker did not accept the event")

            await retry_async(
                publish,
                logger=logger,
                description=f"publish {event['eventType']} for record {record_id}",
            )

        await save_then_send(
            config_service,
            build_stored_document_cleanup_events(org_id=org_id, document_ids=files, connector_id=connector_id),
            send,
            logger,
        )
    except Exception as e:
        logger.error(
            "Could not schedule the removal of record %s's stored files; nothing was deleted: %s",
            record_id, e,
        )
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value,
            detail="We couldn't schedule the removal of this file, so nothing was deleted. Please try again.",
        ) from e


def mark_user_forced_reindex(event_data: dict) -> None:
    """A user's Force reindex re-parses and re-indexes: every stored paid result is bypassed and paid for again.

    A record event carries it directly; a sync-events reindex carries ``force``, which the handler that walks the
    records turns into the same flag on each record event it publishes.
    """
    payload = event_data.get("payload")
    if not isinstance(payload, dict):
        return
    if event_data.get("topic") == "record-events":
        payload["forceReindex"] = True
        payload["refreshPaidOutputs"] = True
        # The refresh's identity: stored on the record before the publish (below) and copied by every re-send. Only while the writes are
        # on: the consumer keys a refresh's purge on it, and an older worker keys that on the delivery id.
        if refresh_intent.write_enabled():
            payload["refreshIntentId"] = uuid4().hex
    else:
        payload["force"] = True


def _parse_reindex_body(request_body: dict | None) -> tuple[int, list[str] | None]:
    """Parse depth and optional statusFilters from a reindex request body."""
    if not request_body:
        return 0, None
    depth = request_body.get("depth", 0)
    if isinstance(depth, bool) or not isinstance(depth, int):
        raise HTTPException(
            status_code=HttpStatusCode.UNPROCESSABLE_ENTITY.value,
            detail="depth must be a whole number.",
        )
    raw_filters = request_body.get("statusFilters")
    if raw_filters is None:
        return depth, None
    if not isinstance(raw_filters, list) or not all(isinstance(s, str) for s in raw_filters):
        raise HTTPException(
            status_code=400,
            detail="statusFilters must be an array of strings",
        )
    return depth, raw_filters if raw_filters else None


def _parse_status_filters(request_body: dict | None) -> list[str] | None:
    """Parse optional statusFilters from a reindex request body (no depth)."""
    if not request_body:
        return None
    raw_filters = request_body.get("statusFilters")
    if raw_filters is None:
        return None
    if not isinstance(raw_filters, list) or not all(isinstance(s, str) for s in raw_filters):
        raise HTTPException(
            status_code=400,
            detail="statusFilters must be an array of strings",
        )
    return raw_filters if raw_filters else None


def _parse_stages(request_body: dict[str, Any] | None) -> list[str] | None:
    """Parse optional ``stages``: only these stages re-run, on records selected by their own status."""
    body = cast("dict[str, object]", request_body or {})
    if "stages" not in body:
        return None
    # An explicit null is not "omitted": it would turn a stage retry into a full reindex.
    raw = body["stages"]
    items = cast("list[object]", raw) if isinstance(raw, list) else []
    names = [s for s in items if isinstance(s, str)]
    if not names or len(names) != len(items):
        raise HTTPException(status_code=400, detail="stages must be a non-empty array of stage names")
    unknown = sorted(set(names) - RETRYABLE_STAGES.keys())
    if unknown:
        raise HTTPException(
            status_code=400, detail=f"unknown stages {unknown}; stages that can be re-run: {sorted(RETRYABLE_STAGES)}"
        )
    if len({RETRYABLE_STAGES[s] for s in names}) > 1:
        raise HTTPException(
            status_code=400,
            detail="stages re-run together must be selected the same way: by the same record status, or each on its own",
        )
    return list(dict.fromkeys(names))


async def _refuse_reindex_of_chat_content(
    graph_provider: IGraphDBProvider, record_id: str, user_id: str, org_id: str, result: dict,
) -> None:
    """A chat attachment or agent artifact is in no knowledge base, so the provider answers 404 for it;
    a reader is told why instead. Asked only of a reader, so no one else learns the record exists."""
    if str(result.get("code")) != str(HttpStatusCode.NOT_FOUND.value):
        return
    doc = await get_document_or_503(graph_provider, record_id, CollectionNames.RECORDS.value)
    if doc and is_chat_content(doc) and await read_or_503(
        can_read_record(graph_provider, user_id=user_id, org_id=org_id, record=doc)
    ):
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="This file was attached or made in a chat and is read from there. It is not indexed, so it cannot be reindexed.",
        )


@router.post(
    "/api/v1/records/{record_id}/reindex",
    dependencies=[
        Depends(require_scopes(OAuthScopes.CONNECTOR_SYNC, OAuthScopes.KB_WRITE)),
        Depends(keep_path_inside_connection),
    ],
)
async def reindex_single_record(
    record_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    kafka_service: KafkaService = Depends(get_kafka_service),
) -> dict:
    """
    Reindex a single record with permission validation.

    Request Body (optional):
        depth: int - Depth of children to reindex.
               -1 = unlimited, 0 = only this record (default),
               1 = direct children, 2 = children + grandchildren, etc.
    """
    try:
        container = request.app.container
        logger = container.logger()
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")

        request_body = await read_json_object(request, required=False)
        depth, status_filters = _parse_reindex_body(request_body)

        logger.info(
            f"🔄 Attempting to reindex record {record_id} with depth {depth}, "
            f"status_filters={status_filters}"
        )

        result = await graph_provider.reindex_single_record(
            record_id=record_id,
            user_id=user_id,
            org_id=org_id,
            depth=depth,
            request=request,
            status_filters=status_filters,
        )

        if result["success"]:
            # Only after the provider's access and disabled checks, so a caller
            # without access cannot learn from a 409 that the record exists.
            await refuse_node_outside_family(request.state.user, graph_provider, record_id, REINDEX)
            await require_connector_not_locked_for_record(record_id, graph_provider)
            await edition_services.admit_reindex(request, record_id=record_id, depth=depth)

            event_data = result.get("eventData")
            if event_data and event_data.get("topic") == "record-events":
                # A single file: clear any terminal status so the consumer's COMPLETED gate does not skip the event (promoted
                # to QUEUED once published). Only after the checks above, so a refused reindex leaves the record as it was.
                await graph_provider.update_indexing_status_for_record_ids([record_id], ProgressStatus.NOT_STARTED.value)
                if isinstance(event_data.get("payload"), dict):
                    # Someone asked for this one file: its indexing outcome is reported to registered listeners.
                    event_data["payload"]["recordEvents"] = True
            event_published = False
            if event_data and request_body and request_body.get("force") is True:
                mark_user_forced_reindex(event_data)
                forced_payload = event_data.get("payload")
                if (
                    event_data.get("topic") == "record-events"
                    and isinstance(forced_payload, dict)
                    and forced_payload.get("refreshIntentId")
                    and refresh_intent.write_enabled()
                ):
                    # Before the publish: a publish that fails, or a message that is lost, leaves the request on the record.
                    await graph_provider.update_record_fields_for_ids(
                        [record_id],
                        refresh_intent.intent_fields(forced_payload["refreshIntentId"], get_epoch_timestamp_in_ms()),
                    )
            if event_data:
                try:
                    timestamp = get_epoch_timestamp_in_ms()
                    event = {
                        "eventType": event_data["eventType"],
                        "timestamp": timestamp,
                        "payload": event_data["payload"]
                    }
                    # One file a user asked for goes ahead of the connectors' backlog, on the priority topic.
                    topic = Topic.RECORD_EVENTS_PRIORITY.value if event_data["topic"] == "record-events" else event_data["topic"]
                    await kafka_service.publish_event(topic, event)
                    event_published = True
                    logger.info(f"✅ Published {event_data['eventType']} event for record {record_id}")
                    # Only the single-record path owns this record's status; the
                    # sync-events paths hand off to the reindex handler instead.
                    if event_data["topic"] == "record-events":
                        await graph_provider.compare_and_set_indexing_status(
                            [record_id],
                            ProgressStatus.NOT_STARTED.value,
                            ProgressStatus.QUEUED.value,
                        )
                except Exception as e:
                    if not event_published:
                        log_failure(
                            logger, "reindex.publish_failed", e, include_error_text=False, record_id=record_id,
                        )
                        raise HTTPException(
                            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value,
                            detail=action_failed("start reindexing this file"),
                        ) from e
                    # Published: indexing sets the status itself, so the file only shows Not started until then.
                    log_failure(
                        logger, "reindex.mark_queued_failed", e, include_error_text=False, record_id=record_id,
                    )

            logger.info(f"✅ Successfully initiated reindex for record {record_id} with depth {depth}")
            return {
                "success": True,
                "message": f"Reindex initiated for record {record_id}" + (f" with depth {depth}" if depth != 0 else ""),
                "recordId": result.get("recordId"),
                "recordName": result.get("recordName"),
                "connector": result.get("connector"),
                "eventPublished": event_published,
                "userRole": result.get("userRole"),
                "depth": depth
            }
        else:
            # Logged once, by the request line: INFO for a refusal (4xx), ERROR for a failure (5xx).
            await _refuse_reindex_of_chat_content(graph_provider, record_id, user_id, org_id, result)
            status_code, detail = provider_failure(result, "reindex this file")
            raise HTTPException(status_code=status_code, detail=detail)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Error reindexing record {record_id}: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=action_failed("start reindexing this file")
        ) from e

@router.get("/api/v1/stats", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.KB_READ)), Depends(keep_connector_inside_connection)])
async def get_connector_stats_endpoint(
    request: Request,
    connector_id: str,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider)
)-> dict[str, Any]:
    try:
        logger = request.app.container.logger()
        connector_registry = request.app.state.connector_registry
        org_id = request.state.user.get("orgId")

        await authorize_connector_stats(
            request, graph_provider, connector_registry, connector_id, org_id
        )
        await refuse_node_outside_family(request.state.user, graph_provider, connector_id, READ)

        result = await connector_stats(graph_provider, org_id, connector_id, request.state.user.get("userId"))
        if result["success"]:
             return {"success": True, "data": result["data"]}
        else:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=f"No data found for connector {connector_id}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting connector stats: {str(e)}")
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=action_failed("load connector activity")) from e

@router.get("/api/v1/progress", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.KB_READ)), Depends(keep_connector_inside_connection)])
async def get_connector_progress_endpoint(
    request: Request,
    connector_id: str,
    detail: Literal["summary", "full"] = "summary",
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict[str, Any]:
    """What a connector or collection is doing: the running sync, its last runs, and indexing."""
    logger = request.app.container.logger()
    try:
        org_id = org_context.current_org_id()
        await authorize_connector_stats(
            request, graph_provider, request.app.state.connector_registry, connector_id, org_id
        )
        await refuse_node_outside_family(request.state.user, graph_provider, connector_id, READ)
        view = await build_progress_view(graph_provider, org_id, connector_id, detail=detail)
        if view is None:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=f"Connector {connector_id} not found")
        return {"success": True, "data": view}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting connector progress: {str(e)}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=action_failed("load connector progress")
        ) from e

@router.post(
    "/api/v1/record-groups/{record_group_id}/reindex",
    dependencies=[
        Depends(require_scopes(OAuthScopes.CONNECTOR_SYNC, OAuthScopes.KB_WRITE)),
        Depends(keep_path_inside_connection),
    ],
)
async def reindex_record_group(
    record_group_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    kafka_service: KafkaService = Depends(get_kafka_service),
) -> dict:
    """
    Reindex all records in a record group up to a specified depth
    """
    try:
        container = request.app.container
        logger = container.logger()
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")

        request_body = await read_json_object(request, required=False)
        depth, status_filters = _parse_reindex_body(request_body)

        logger.info(
            f"🔄 Attempting to reindex record group {record_group_id} with depth {depth}, "
            f"status_filters={status_filters}"
        )

        # Get record group data and validate permissions (does not publish events)
        result = await graph_provider.reindex_record_group_records(
            record_group_id=record_group_id,
            depth=depth,
            user_id=user_id,
            org_id=org_id
        )

        if not result["success"]:
            status_code, detail = provider_failure(result, "reindex these files")
            raise HTTPException(status_code=status_code, detail=detail)

        await refuse_node_outside_family(request.state.user, graph_provider, record_group_id, REINDEX)
        await require_connector_not_locked_for_record_group(record_group_id, graph_provider)

        # Publish reindex event (router is responsible for event publishing)
        connector_id = result.get("connectorId")
        await edition_services.admit_reindex(request, connector_id=connector_id)
        connector_name = result.get("connectorName")
        user_key = result.get("userKey")
        depth = result.get("depth", depth)

        try:
            connector_normalized = connector_name.replace(" ", "").lower()
            event_type = f"{connector_normalized}.reindex"

            event_data = build_reindex_event(
                event_type=event_type,
                org_id=org_id,
                connector_id=connector_id,
                connector_name=connector_normalized,
                record_group_id=record_group_id,
                depth=depth,
                user_key=user_key,
                status_filters=status_filters,
            )

            # Publish event directly using KafkaService
            timestamp = get_epoch_timestamp_in_ms()
            event = {
                "eventType": event_data["eventType"],
                "timestamp": timestamp,
                "payload": event_data["payload"]
            }
            await kafka_service.publish_event(event_data["topic"], event)
            logger.info(f"✅ Published {event_type} event for record group {record_group_id}")

            return {
                "success": True,
                "message": f"Reindex initiated for record group {record_group_id} with depth {depth}",
                "recordGroupId": record_group_id,
                "depth": depth,
                "connectorId": connector_id,
                "connector": connector_normalized,
                "eventPublished": True
            }
        except Exception as event_error:
            logger.error(f"❌ Failed to publish reindex event: {str(event_error)}")
            raise HTTPException(
                status_code=500,
                detail=action_failed("start reindexing these files")
            ) from event_error

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Error reindexing record group {record_group_id}: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=action_failed("start reindexing these files")
        ) from e


async def _accept_vector_store_job(
    request: Request,
    *,
    operation: str,
    kafka_service: KafkaService,
) -> dict:
    if not is_request_admin(request):
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail="Admin access required",
        )
    user = getattr(request.state, "user", None) or {}
    org_id = user.get("orgId")
    user_id = user.get("userId")
    container: ConnectorAppContainer = request.app.container
    logger = container.logger()
    config_service = container.config_service()
    graph_provider = request.app.state.graph_provider

    try:
        lock, redis = await acquire_rebuild_lock(config_service)
    except VectorStoreRebuildBusyError as exc:
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            # the rebuild errors carry messages written for the person asking
            detail=str(exc),  # user-written message
        ) from exc

    if operation == "reindex":
        try:
            if await get_cleanup_phase(redis) == PHASE_DROPPING:
                await release_rebuild_lock(lock, redis)
                raise HTTPException(
                    status_code=HttpStatusCode.CONFLICT.value,
                    detail="Vector-store cleanup is still dropping the collection",
                )
        except HTTPException:
            raise
        except Exception:
            await release_rebuild_lock(lock, redis)
            raise

    # Gate on outstanding indexing before either job is scheduled. Both mutate
    # the vector store underneath the indexing pipeline: a cleanup can wipe
    # points a concurrent run just wrote (and that record stays COMPLETED, since
    # the status reset skips IN_PROGRESS), and a reindex racing a live index of
    # the same VRID can interleave delete-then-upsert into duplicates.
    try:
        apps = await list_rebuild_apps(graph_provider, org_id=org_id)
        # A cleanup is how an index is moved to another weight precision: while indexing is waiting for the
        # embedding precision its queued records are not work in flight, so only IN_PROGRESS ones are counted.
        waiting_for_precision = operation == "cleanup" and await precision_wait_in_force(config_service)
        await assert_no_indexing_in_flight(graph_provider, apps, waiting_for_precision=waiting_for_precision)
    except VectorStoreRebuildConflictError as exc:
        await release_rebuild_lock(lock, redis)
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            # the rebuild errors carry messages written for the person asking
            detail=str(exc),  # user-written message
        ) from exc
    except Exception:
        await release_rebuild_lock(lock, redis)
        raise

    # Everything from here until the job is scheduled still owns the lock: only a
    # scheduled job releases it (in its finally). Any failure in between —
    # resolving the data store, or spawning the task — must release it here, or
    # the key stays set and every later request 409s until the TTL expires.
    job = None
    try:
        if operation == "cleanup":
            job = start_vector_store_cleanup(
                logger=logger,
                config_service=config_service,
                graph_provider=graph_provider,
                kafka_service=kafka_service,
                lock=lock,
                redis=redis,
                org_id=org_id,
                user_id=user_id,
                apps=apps,
                waiting_for_precision=waiting_for_precision,
            )
        else:
            data_store = await container.data_store()
            job = start_vector_store_reindex(
                logger=logger,
                graph_provider=graph_provider,
                data_store_provider=data_store,
                config_service=config_service,
                lock=lock,
                redis=redis,
                apps=apps,
            )

        started = await schedule_vector_store_job_async(job)
    except Exception:
        # Reachable only before the job was scheduled, so nothing else will ever
        # release this lock or await this coroutine.
        if job is not None:
            job.close()
        await release_rebuild_lock(lock, redis)
        raise

    # Raised outside the try: this path already released the lock, and catching
    # it above would release a second time.
    if not started:
        # The coroutine was built but never scheduled; closing it keeps Python
        # from emitting a "coroutine was never awaited" warning on a path that
        # is otherwise a clean 409.
        job.close()
        await release_rebuild_lock(lock, redis)
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            detail="A vector-store cleanup or reindex job is already running",
        )
    return {"accepted": True, "operation": operation}


@router.post(
    "/api/v1/connectors/vector-store/cleanup",
    status_code=HttpStatusCode.ACCEPTED.value,
    dependencies=[
        Depends(_require_vector_store_rebuild_enabled),
        Depends(require_scopes(OAuthScopes.CONNECTOR_SYNC)),
        Depends(refuse_any_connection_limit),
    ],
)
async def cleanup_vector_store(
    request: Request,
    kafka_service: KafkaService = Depends(get_kafka_service),
) -> dict:
    """Drop and recreate the shared records vector collection. Admin only."""
    try:
        return await _accept_vector_store_job(
            request, operation="cleanup", kafka_service=kafka_service
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=action_failed("start the search index cleanup")
        ) from e


@router.post(
    "/api/v1/connectors/vector-store/reindex",
    status_code=HttpStatusCode.ACCEPTED.value,
    dependencies=[
        Depends(_require_vector_store_rebuild_enabled),
        Depends(require_scopes(OAuthScopes.CONNECTOR_SYNC)),
        Depends(refuse_any_connection_limit),
    ],
)
async def reindex_vector_store(
    request: Request,
    kafka_service: KafkaService = Depends(get_kafka_service),
) -> dict:
    """Re-embed every connector from blob storage. Admin only. Does not drop the collection."""
    try:
        return await _accept_vector_store_job(
            request, operation="reindex", kafka_service=kafka_service
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=action_failed("start the search index rebuild")
        ) from e


@router.post("/api/v1/connectors/{connector_id}/reindex", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_SYNC, OAuthScopes.KB_WRITE)), Depends(keep_connector_inside_connection), Depends(require_connector_not_locked)])
async def reindex_connector(
    connector_id: str,
    request: Request,
    kafka_service: KafkaService = Depends(get_kafka_service),
) -> dict:
    """
    Reindex all records for a connector instance (connector-wide reindex).

    This covers both external connectors (reindex by status, e.g. FAILED) and
    KB app instances (a KB is itself a connector instance; omitting
    statusFilters means "reindex everything" for a KB — see event_service.py's
    _handle_reindex status-filter defaulting).

    Request Body (optional):
        statusFilters: list[str] - indexing statuses to reindex (e.g. ["FAILED"]).
                       Omit to reindex everything.
        stages: list[str] - re-run only these pipeline stages (["classify"] or ["entities"]) on
                records whose stage status matches statusFilters (default FAILED):
                extractionStatus for classify, the entities stage state for entities;
                nothing is re-parsed or re-embedded.
    """
    try:
        container = request.app.container
        logger = container.logger()
        connector_registry = request.app.state.connector_registry
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        is_admin = is_request_admin(request)

        if not user_id or not org_id:
            raise HTTPException(status_code=401, detail="User not authenticated")

        request_body = await read_json_object(request, required=False)
        status_filters = _parse_status_filters(request_body)
        stages = _parse_stages(request_body)

        instance = await connector_registry.get_connector_instance(
            connector_id=connector_id,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin,
        )
        
        # KB permission fallback: if instance not found via registry, check if it's a
        # KB collection and the user has OWNER/WRITER/READER role
        if not instance:
            graph_provider = request.app.state.graph_provider
            app_doc = await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value)
            
            if app_doc and app_doc.get("type") == Connectors.KNOWLEDGE_BASE.value:
                # This is a KB collection, check KB permissions
                user = await get_user_or_503(graph_provider, user_id)
                user_role = user and await graph_provider.get_user_kb_permission(
                    connector_id, user.get("_key"), org_id=org_id
                )
                if user_role in ("OWNER", "WRITER", "READER"):
                    # Build minimal instance dict from app doc to continue
                    instance = {
                        "type": app_doc.get("type"),
                        "isActive": app_doc.get("isActive", False),
                        "name": app_doc.get("name", connector_id),
                    }
                elif user_role:
                    raise HTTPException(
                        status_code=403,
                        detail="Insufficient KB permissions. Required: OWNER, WRITER, or READER",
                    )
        
        if not instance:
            raise HTTPException(
                status_code=404,
                detail=not_found("This connector"),
            )
        if not instance.get("isActive", False):
            raise HTTPException(
                status_code=409,
                detail=f"The connector '{instance.get('name', connector_id)}' is currently disabled. Enable it and try again.",
            )
        refuse_uncovered_family(request.state.user, app_family(instance), REINDEX)

        await edition_services.admit_reindex(request, connector_id=connector_id)

        connector_type = instance.get("type", "")
        connector_normalized = connector_type.replace(" ", "").lower()
        event_type = f"{connector_normalized}.reindex"

        logger.info(
            f"🔄 Attempting to reindex connector {connector_id} ({connector_normalized}), "
            f"status_filters={status_filters}"
        )

        event_data = build_reindex_event(
            event_type=event_type,
            org_id=org_id,
            connector_id=connector_id,
            connector_name=connector_normalized,
            status_filters=status_filters,
            stages=stages,
        )

        try:
            timestamp = get_epoch_timestamp_in_ms()
            event = {
                "eventType": event_data["eventType"],
                "timestamp": timestamp,
                "payload": event_data["payload"],
            }
            await kafka_service.publish_event(event_data["topic"], event)
            logger.info(f"✅ Published {event_type} event for connector {connector_id}")
        except Exception as event_error:
            logger.error(f"❌ Failed to publish reindex event: {str(event_error)}")
            raise HTTPException(
                status_code=500,
                detail=action_failed("start reindexing this connector"),
            ) from event_error

        return {
            "success": True,
            "message": f"Reindex initiated for connector {connector_id}",
            "connectorId": connector_id,
            "connector": connector_normalized,
            "eventPublished": True,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Error reindexing connector {connector_id}: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=action_failed("start reindexing this connector")
        ) from e


_MAX_AGENT_NAMES_DISPLAY = 3
# Agents looked at to find those names; one read each.
_MAX_AGENTS_LOOKED_AT = 50


async def _agent_names_open_to(
    graph_provider: IGraphDBProvider, agents: list[dict[str, Any]], user_id: str, org_id: str,
) -> list[str]:
    """The names of the first few of ``agents`` the person can open."""
    user = await graph_provider.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id)
    user_key = str((user or {}).get("_key") or (user or {}).get("id") or "")
    names: list[str] = []
    for agent in agents[:_MAX_AGENTS_LOOKED_AT] if user_key else []:
        if await check_agent_permission_or_503(graph_provider, agent["id"], user_key, org_id):
            names.append(agent["name"])
            if len(names) == _MAX_AGENT_NAMES_DISPLAY:
                break
    return names


def _format_connector_in_use_detail(connector_name: str, agent_names: list[str], unnamed: int = 0) -> str:
    """Build the 409 detail message for a connector that is in use by agents, ``unnamed`` of them only counted."""
    total = len(agent_names) + unnamed
    if not agent_names:
        if total == 1:
            who = "an agent you can't open. Its owner has to remove it from the agent first."
        elif total <= _MAX_AGENTS_LOOKED_AT:
            who = f"{total} agents you can't open. Their owners have to remove it from the agents first."
        else:  # not all of them were looked at
            who = f"{total} agents. It has to be removed from all of them first."
        return f"Cannot delete connector '{connector_name}': currently in use by {who}"
    if total == 1:
        return (
            f"Cannot delete connector '{connector_name}': currently in use by "
            f"agent '{agent_names[0]}'. Remove it from the agent first."
        )
    names_display = ", ".join(f"'{n}'" for n in agent_names[:_MAX_AGENT_NAMES_DISPLAY])
    if total > (named := min(len(agent_names), _MAX_AGENT_NAMES_DISPLAY)):
        names_display += f" and {total - named} more"
    return (
        f"Cannot delete connector '{connector_name}': currently in use by "
        f"{total} agents ({names_display}). Remove it from all agents first."
    )


def _validate_connector_deletion_permissions(
    instance: dict[str, Any],
    user_id: str,
    *,
    is_admin: bool,
    logger: logging.Logger,
) -> None:
    """
    Validate that the user has permission to delete the connector instance.

    Permission rule, for either scope: **an administrator, or the user who
    created it.**

    Deletion is uniform where access is not. ``_can_access_connector`` still
    keeps an administrator out of another user's personal connector for reads
    and updates — seeing or altering someone's private data is a different act
    from removing a connector that should no longer exist. Admins already carry
    the authority to remove a member entirely, so withholding the narrower
    power to clean up their connector left orphaned instances no one could
    delete once their creator was gone.

    Tenant isolation is enforced upstream in ``_can_access_connector``: the
    instance has already been matched to the caller's organization before this
    runs.

    Args:
        instance: Connector instance dictionary
        user_id: ID of the user attempting deletion
        is_admin: Whether the user is an administrator
        logger: Logger instance

    Raises:
        HTTPException: 403 if user doesn't have permission to delete
    """
    created_by = instance.get("createdBy")

    if is_admin or created_by == user_id:
        return

    raise HTTPException(
        status_code=HttpStatusCode.FORBIDDEN.value,
        detail="Only the creator or an administrator can delete this connector"
    )


async def check_beta_connector_access(
    connector_type: str,
    request: Request
) -> None:
    """
    Check if the connector is a beta connector and if beta connectors are enabled.
    Raises HTTPException if beta connectors are disabled and the connector is beta.

    Args:
        connector_type: Type of the connector
        request: FastAPI request object

    Raises:
        HTTPException: 403 if beta connectors are disabled and connector is beta
    """
    try:
        container = request.app.container
        feature_flag_service = await container.feature_flag_service()

        # Refresh feature flags to get latest values
        try:
            await feature_flag_service.refresh()
        except Exception as e:
            container.logger().debug(f"Feature flag refresh failed: {e}")

        # Check if beta connectors are enabled
        beta_enabled = feature_flag_service.is_feature_enabled(CONFIG.ENABLE_BETA_CONNECTORS)

        if not beta_enabled:
            # Check if this connector is a beta connector
            beta_connectors = ConnectorFactory.list_beta_connectors()
            normalized_name = connector_type.replace(' ', '').lower()

            if normalized_name in beta_connectors:
                raise HTTPException(
                    status_code=403,
                    detail=f"Beta connectors are not enabled. The connector '{connector_type}' is a beta connector and cannot be accessed. Please enable beta connectors in platform settings to use this connector."
                )
    except HTTPException:
        raise
    except Exception as e:
        # On error, log but don't block access (fail-open for safety)
        container = request.app.container
        container.logger().debug(f"Beta connector check failed: {e}")


def _encode_state_with_instance(state: str, connector_id: str) -> str:
    """
    Encode OAuth state with connector instance key.

    Args:
        state: Original OAuth state
        connector_id: Connector instance key (_key)

    Returns:
        Encoded state containing both original state and connector_id
    """
    state_data = {
        "state": state,
        "connector_id": connector_id
    }
    return base64.urlsafe_b64encode(
        json.dumps(state_data).encode()
    ).decode()


def _decode_state_with_instance(encoded_state: str) -> dict[str, str]:
    """
    Decode OAuth state to extract original state and connector_id.
    Args:
        encoded_state: Encoded state string

    Returns:
        Dictionary with 'state' and 'connector_id'

    Raises:
        ValueError: If state cannot be decoded, or is not a string state and connector_id
    """
    try:
        decoded = base64.urlsafe_b64decode(encoded_state.encode()).decode()
        state_data = json.loads(decoded)
        if not (isinstance(state_data, dict) and all(isinstance(state_data.get(k), str) for k in ("state", "connector_id"))):
            raise ValueError("not a state and a connector_id")
        return state_data
    except Exception as e:
        raise ValueError(f"Invalid state format: {e}") from e


def _get_config_path_for_instance(connector_id: str) -> str:
    """
    Get etcd configuration path for a connector instance.

    Args:
        connector_id: Connector instance key (_key)

    Returns:
        Configuration path in etcd
    """
    return f"/services/connectors/{connector_id}/config"


async def _get_settings_base_path(graph_provider: IGraphDBProvider) -> str:
    """
    Determine frontend settings base path based on organization account type.

    Args:
        graph_provider: Graph DB provider instance

    Returns:
        Settings base path URL
    """
    try:
        organizations = await graph_provider.get_all_documents(
            CollectionNames.ORGS.value
        )

        if isinstance(organizations, list) and len(organizations) > 0:
            account_type = str(
                (organizations[0] or {}).get("accountType", "")
            ).lower()

            if account_type in ["business", "organization", "enterprise"]:
                return "/account/company-settings/settings/connector"

    except Exception:
        pass

    return "/account/individual/settings/connector"


# ============================================================================
# Registry & Instance Endpoints
# ============================================================================

@router.get("/api/v1/connectors/registry", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
async def get_connector_registry(
    request: Request,
    scope: str | None = Query(None, description="personal | team"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=200),
    search: str | None = Query(None, description="Search by name/group/description"),
) -> dict[str, Any]:
    """
    Get all available connector types from registry.

    This endpoint returns connector types that can be configured,
    not the configured instances.

    Args:
        request: FastAPI request object

    Returns:
        Dictionary with success status and list of available connectors

    Raises:
        HTTPException: 404 if no connectors found in registry
    """
    connector_registry = request.app.state.connector_registry
    container = request.app.container
    logger = container.logger()
    graph_provider = request.app.state.graph_provider

    try:
        # Validate scope
        if scope and scope not in allowed_connector_list_scopes:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"Invalid scope. Must be one of: {', '.join(sorted(allowed_connector_list_scopes))}"
            )

        # Get account type to filter beta connectors for enterprise accounts
        account_type = None
        try:
            user = getattr(request.state, 'user', None)
            if user and user.get("orgId"):
                account_type = await graph_provider.get_account_type(user.get("orgId"))
        except Exception as e:
            # If we can't get account type, log but don't fail (fail-open)
            logger.debug(f"Could not get account type: {e}")

        is_admin = is_request_admin(request)
        result = await connector_registry.get_all_registered_connectors(
            is_admin=is_admin,
            scope=scope,
            page=page,
            limit=limit,
            search=search,
            account_type=account_type
        )

        if not result:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="No connectors found in registry"
            )

        return {
            "success": True,
            **result
        }
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"❌ Error getting connector registry: {str(e)}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load the list of connectors")
        ) from e



# Bounded concurrency for the cross-org config_service fan-out below.
# Each connector requires one config_service.get_config call; we batch
# them so we don't open hundreds of simultaneous KV-store requests
# (which would spike memory + risk rate limits) while still cutting
# wall-clock vs. a serial loop on large deployments.
_INTERNAL_ALL_SCHEDULED_BATCH_SIZE = 50


async def _fetch_connector_sync_block(
    connector_id: str,
    config_service: Any,
    logger: Any,
) -> tuple[dict[str, Any] | None, bool]:
    """
    Fetch one connector's persisted config.

    Returns ``(sync, read_failed)``. A missing or malformed config is
    ``(None, False)`` and can be omitted. A thrown read is ``(None, True)``
    so the page can say it is incomplete instead of looking like that
    connector is not scheduled.
    """
    config_path = _get_config_path_for_instance(connector_id)
    try:
        # Without raise_on_error the store answers None for an unreadable value,
        # which would look like a connector with no config.
        config = await config_service.get_config(config_path, raise_on_error=True)
    except Exception as cfg_err:
        # An unreadable value too: the page says it is incomplete, and the other connectors still list.
        logger.warning(
            "Failed to read config for connector %s (path=%s): %s",
            connector_id,
            config_path,
            cfg_err,
        )
        return None, True
    if not isinstance(config, dict):
        logger.debug(
            "Connector %s has no config at path=%s (got %s)",
            connector_id,
            config_path,
            type(config).__name__,
        )
        return None, False
    sync = config.get("sync") or {}
    if not isinstance(sync, dict):
        logger.debug(
            "Connector %s sync block is not a dict: %s",
            connector_id,
            type(sync).__name__,
        )
        return None, False
    logger.debug("Connector %s sync block: %s", connector_id, sync)
    return sync, False


_MAX_LISTED_CONNECTOR_IDS = 200


async def _connector_schedule_state(
    connector_id: str,
    graph_provider: IGraphDBProvider,
    config_for_org: Callable[[str | None], Any],
    logger: logging.Logger,
) -> dict[str, Any]:
    """What decides one connector's schedule, for a caller that must not read a gap as "sync is off".

    ``config_for_org`` gives the settings store as the connector's own org sees it: the caller is a
    cross-org service whose token names no real org.

    ``missing``: no such connector. ``deleting``: it is being deleted. ``unreadable``: its settings could not be read, or no
    organization is certain to own it, so the caller keeps the schedule it has and asks again later. A sync of a connector that
    is nobody's is refused when it starts (``EventService``).
    """
    try:
        # Raising: a read that failed must not look like a connector that is gone.
        doc = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
    except Exception as e:
        logger.warning("Failed to read connector %s: %s", connector_id, e)
        return {"connectorId": connector_id, "unreadable": True}
    if not doc:
        return {"connectorId": connector_id, "missing": True}
    org_id = org_of(doc)      # PostgreSQL also gives a legacy app's partition
    if not org_id:
        # A legacy app has its org only on its org-app edge.
        try:
            org_id = await run_org_from_app_edge(graph_provider, connector_id)
        except Exception as e:
            log_failure(logger, "connector.route.failed", e, include_error_text=False, op="schedule_state_org", connector_id=connector_id)
            return {"connectorId": connector_id, "unreadable": True}
    if not org_id or org_id == NOBODYS_ORG:
        return {"connectorId": connector_id, "unreadable": True}
    item: dict[str, Any] = {
        "connectorId": connector_id,
        "type": doc.get("type"),
        "orgId": org_id,
        "ownerUserId": doc.get("createdBy"),
        "isActive": bool(doc.get("isActive")),
        "deleting": doc.get("status") == APP_STATUS_DELETING,
    }
    if is_custom_source(doc):
        return {**item, "sync": {}}
    try:
        # Raising, and uncached: a store error otherwise reads as no settings, which removes the schedule.
        config = await config_for_org(org_id).get_config(
            _get_config_path_for_instance(connector_id), use_cache=False, raise_on_error=True,
        )
    except Exception as e:
        # An unreadable value too: the caller keeps the schedule it has, as for a store error.
        logger.warning("Failed to read config for connector %s: %s", connector_id, e)
        return {**item, "sync": None, "unreadable": True}
    sync = (config or {}).get("sync") if isinstance(config, dict) else None
    return {**item, "sync": sync if isinstance(sync, dict) else {}}


_SCHEDULE_SWEEP_JOB = "connector_schedule_listing"
_APPS_READ_PAGE = 1000


async def _active_connectors_of_every_org(
    graph_provider: IGraphDBProvider, logger: logging.Logger,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Every org's active connectors, each org read under its own context, in a stable order; and the orgs whose read failed.

    shortcut: every page call reads every org's connectors and slices; page by an (org, key) cursor if connector counts reach the thousands.
    """
    found: dict[tuple[str, str], dict[str, Any]] = {}
    no_org: dict[str, tuple[dict[str, Any], str]] = {}      # apps with no orgId, by id: (the doc, the first org that read it)
    visited: list[str] = []

    def candidate(doc: dict[str, Any], connector_id: str, org_id: str) -> dict[str, Any]:
        return {"connectorId": connector_id, "connectorType": doc["type"], "orgId": org_id, "createdBy": doc.get("createdBy")}

    async def one_org(org_id: str) -> None:
        visited.append(org_id)
        apps: list[dict[str, Any]] = []
        after: str | None = None
        while True:
            # Raising: Neo4j and ArangoDB answer a failed read with no rows, which would read as an org with no schedules.
            batch = await graph_provider.get_documents_paginated(
                CollectionNames.APPS.value, limit=_APPS_READ_PAGE, filters={"isActive": True},
                sort_field="_key", after_key=after, raise_on_error=True,
            )
            apps.extend(batch)
            after = (batch[-1].get("_key") or batch[-1].get("id")) if batch else None
            if len(batch) < _APPS_READ_PAGE or after is None:
                break
        for doc in of_org(apps, org_id):
            connector_id, doc_org = doc.get("_key") or doc.get("id"), doc.get("orgId")
            if not connector_id or not doc.get("type") or is_custom_source(doc):
                continue
            if doc_org:
                found.setdefault((connector_id, doc_org), candidate(doc, connector_id, doc_org))
            else:
                no_org.setdefault(connector_id, (doc, org_id))

    # The caller's token names no org: it may widen into an explicit cross-org scope, inside which each org is bound in turn.
    with system(_SCHEDULE_SWEEP_JOB):
        # Live orgs only: a deleted org keeps no schedule, whatever its apps still say.
        failed = await for_each_org(graph_provider, _SCHEDULE_SWEEP_JOB, one_org, logger, active=True, raise_on_error=True)
        # An app with no orgId gets the org a lookup by id gives it: the one the store records (PostgreSQL: the partition it is in),
        # else the one its org-app edge names; with none, or several, it is nobody's.
        for connector_id, (doc, read_by) in no_org.items():
            try:
                stored = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
                org_id = org_of(stored or {}) or await run_org_from_app_edge(graph_provider, connector_id)
            except Exception as exc:
                logger.warning("connector schedule listing: lookup of %s failed error=%s", connector_id, type(exc).__name__)
                failed += [read_by] if read_by not in failed else []
                continue
            # Only a live org read in this pass gets a schedule; a failed one waits for the next listing.
            if org_id in visited and org_id not in failed:
                found.setdefault((connector_id, org_id), candidate(doc, connector_id, org_id))
    return [found[k] for k in sorted(found)], failed


@router.get(
    "/api/v1/connectors/internal/all-scheduled",
    dependencies=[Depends(require_service_token(TokenScopes.FETCH_CONFIG))],
)
async def get_all_scheduled_connector_instances_internal(
    request: Request,
    page: int = Query(1, ge=1, description="1-based page number"),
    limit: int = Query(50, ge=1, le=200, description="Maximum candidates to process per call"),
    connector_ids: str | None = Query(
        None,
        alias="connectorIds",
        description="Comma-separated ids: return exactly these connectors, active or not, in one page",
    ),
) -> dict[str, Any]:
    """
    Internal cross-org enumeration of connector instances configured for
    SCHEDULED sync. Used by the nodejs scheduled-jobs backfill migration
    to retroactively create BullMQ jobs for connectors saved before the
    nodejs API took ownership of scheduling.

    Pagination: the caller steps through pages starting at page=1. Each
    page returns up to `limit` active connector candidates filtered to
    those with `selectedStrategy = SCHEDULED`, plus a `hasMore` flag so
    the caller knows when to stop. Each org's connectors are read under that
    org's own context; an org whose read fails is named in `failedOrgs` and
    the page is `partial`, while the other orgs are still listed.

    Auth: relies on the global JWT middleware. Caller must mint a scoped
    service token (FETCH_CONFIG-equivalent) since this endpoint reads
    across all organizations and is not user-scoped.

    Response shape per page:
        {
            "success": true,
            "items": [
                {
                    "connectorId": <_key>,
                    "type": <connector type, e.g. 'Confluence'>,
                    "orgId": <org _key>,
                    "ownerUserId": <createdBy>,
                    "isActive": bool,
                    "sync": <full sync block from config_service>
                },
                ...
            ],
            "hasMore": bool,
            "partial": bool,  # true when a config or org read failed and items is incomplete
            "failedOrgs": [<org _key>, ...]  # the orgs whose connectors could not be read
        }
    """
    container = request.app.container
    logger = container.logger()
    graph_provider = request.app.state.graph_provider

    def config_for_org(org_id: str | None) -> Any:  # noqa: ANN401
        # Settings are stored per org; the caller's token names none, so each connector is read in its own, bound to it.
        return resolve_job_config_service(container, org_id, _SCHEDULE_SWEEP_JOB)

    try:
        if isinstance(connector_ids, str):
            ids = list(dict.fromkeys(i.strip() for i in connector_ids.split(",") if i.strip()))[:_MAX_LISTED_CONNECTOR_IDS]
            # The caller's token names no org: a lookup by id is a cross-org read (PostgreSQL serves it through its vetted system path).
            with system(_SCHEDULE_SWEEP_JOB):
                items = [
                    await _connector_schedule_state(cid, graph_provider, config_for_org, logger)
                    for cid in ids
                ]
            return {"success": True, "items": items, "hasMore": False}

        all_candidates, failed_orgs = await _active_connectors_of_every_org(graph_provider, logger)
        skip = (page - 1) * limit
        candidates = all_candidates[skip:skip + limit]
        has_more = len(all_candidates) > skip + limit

        # Fan out config_service calls for the current page only, in bounded
        # batches to avoid opening hundreds of simultaneous KV-store requests.
        items: list[dict[str, Any]] = []
        # A failed org's connectors are missing from the listing: the caller must not take their schedules for orphans.
        partial = bool(failed_orgs)
        config_batch_size = _INTERNAL_ALL_SCHEDULED_BATCH_SIZE
        for batch_start in range(0, len(candidates), config_batch_size):
            batch = candidates[batch_start:batch_start + config_batch_size]
            orgs = [c["orgId"] for c in batch]
            sync_blocks = await asyncio.gather(
                *(
                    _fetch_connector_sync_block(
                        c["connectorId"], config_for_org(org), logger,
                    )
                    for c, org in zip(batch, orgs)
                ),
            )
            for candidate, org, (sync, read_failed) in zip(batch, orgs, sync_blocks):
                cid = candidate["connectorId"]
                if read_failed:
                    partial = True
                    continue
                if sync is None:
                    logger.debug(
                        "Skip connector %s: no config found at expected path", cid
                    )
                    continue
                strategy = str(sync.get("selectedStrategy", "")).upper()
                if strategy != "SCHEDULED":
                    logger.debug(
                        "Skip connector %s: selectedStrategy=%r (not SCHEDULED)",
                        cid,
                        strategy or "(empty)",
                    )
                    continue
                items.append({
                    "connectorId": candidate["connectorId"],
                    "type": candidate["connectorType"],
                    "orgId": org,
                    "ownerUserId": candidate["createdBy"],
                    "isActive": True,
                    "sync": sync,
                })

        logger.info(
            "Internal all-scheduled page: page=%d limit=%d page_candidates=%d "
            "scheduled_in_page=%d has_more=%s partial=%s failed_orgs=%d",
            page,
            limit,
            len(candidates),
            len(items),
            has_more,
            partial,
            len(failed_orgs),
        )
        logger.debug("Items: %s", items)
        return {
            "success": True,
            "items": items,
            "hasMore": has_more,
            "partial": partial,
            "failedOrgs": failed_orgs,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error enumerating scheduled connector instances: %s", str(e))
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load your connectors"),
        ) from e


@router.get("/api/v1/connectors/", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
async def get_connector_instances(
    request: Request,
    scope: str | None = Query(None, description="personal | team"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=200),
    search: str | None = Query(None, description="Search by instance name/type/group"),
    is_authenticated: bool | None = Query(None, alias="isAuthenticated", description="Filter by authentication status"),
    is_active: bool | None = Query(None, alias="isActive", description="Filter by active status"),
    connector_type: str | None = Query(None, alias="connectorType", description="Filter by exact connector type (e.g. 'Confluence')"),
) -> dict[str, Any]:
    """
    Get all configured connector instances.

    This endpoint returns actual configured instances with their status.
    The response intentionally omits the full connector schema (auth fields,
    sync config, filter definitions) — use ``GET /registry/{type}/schema``
    to retrieve that detail when needed.

    Args:
        request: FastAPI request object

    Query parameters:
        scope: personal | team
        page / limit: pagination
        search: full-text search across name, type, appGroup
        isAuthenticated: true → only authenticated instances; false → only unauthenticated
        isActive: true → only active instances; false → only inactive
        connectorType: exact connector type string (e.g. 'Confluence')
    """
    connector_registry = request.app.state.connector_registry
    container = request.app.container
    logger = container.logger()
    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")
    is_admin = is_request_admin(request)
    try:
        logger.info("Getting connector instances")
        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )

        # Validate scope
        if scope and scope not in allowed_connector_list_scopes:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"Invalid scope. Must be one of: {', '.join(sorted(allowed_connector_list_scopes))}"
            )

        result = await connector_page_inside_connection(request, partial(
            connector_registry.get_all_connector_instances,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin,
            scope=scope,
            search=search,
            is_authenticated=is_authenticated,
            is_active=is_active,
            connector_type=connector_type,
        ), page=page, limit=limit)

        return {
            "success": True,
            **result
        }
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"❌ Error getting connector instances: {str(e)}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load your connectors")
        ) from e


# Node's resync (connector:write) checks the connector is active here.
@router.get("/api/v1/connectors/active", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.KB_WRITE, OAuthScopes.CONNECTOR_WRITE))])
async def get_active_connector_instances(request: Request) -> dict[str, Any]:
    """
    Get all active connector instances.

    Args:
        request: FastAPI request object

    Returns:
        Dictionary with active connector instances
    """

    connector_registry = request.app.state.connector_registry
    container = request.app.container
    logger = container.logger()
    try:
        logger.info("Getting active connector instances")
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )
        connectors = await connector_registry.get_active_connector_instances(
            user_id=user_id,
            org_id=org_id,
            is_admin=is_request_admin(request),
        )
        return {
            "success": True,
            "connectors": connectors_inside_connection(request, connectors)
        }
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"Error getting active connector instances: {str(e)}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load your connectors")
        ) from e


@router.get("/api/v1/connectors/inactive", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
async def get_inactive_connector_instances(request: Request) -> dict[str, Any]:
    """
    Get all inactive connector instances.

    Args:
        request: FastAPI request object

    Returns:
        Dictionary with inactive connector instances
    """
    connector_registry = request.app.state.connector_registry
    container = request.app.container
    logger = container.logger()
    try:
        logger.info("Getting inactive connector instances")
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )
        connectors = await connector_registry.get_inactive_connector_instances(
            user_id=user_id,
            org_id=org_id,
            is_admin=is_request_admin(request),
        )
        return {
            "success": True,
            "connectors": connectors_inside_connection(request, connectors)
        }
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"Error getting inactive connector instances: {str(e)}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load your connectors")
        ) from e


@router.get("/api/v1/connectors/configured", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
async def get_configured_connector_instances(
    request: Request,
    scope: str | None = Query(None, description="personal | team"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=200),
    search: str | None = Query(None, description="Search by instance name/type/group"),
) -> dict[str, Any]:
    """
    Get all configured connector instances.

    Args:
        request: FastAPI request object

    Returns:
        Dictionary with configured connector instances
    """
    connector_registry = request.app.state.connector_registry
    container = request.app.container
    logger = container.logger()
    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")
    is_admin = is_request_admin(request)
    try:
        logger.info("Getting configured connector instances")
        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )

        if scope and scope not in allowed_connector_list_scopes:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"Invalid scope. Must be one of: {', '.join(sorted(allowed_connector_list_scopes))}"
            )
        connectors = await connector_page_inside_connection(request, partial(
            connector_registry.get_configured_connector_instances,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin,
            scope=scope,
            search=search,
        ), page=page, limit=limit)

        return {
            "success": True,
            "connectors": connectors
        }
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"❌ Error getting configured connector instances: {str(e)}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load your connectors")
        ) from e

# ============================================================================
# Instance Configuration Endpoints
# ============================================================================

def _has_oauth_credentials(auth_config: dict[str, Any], connector_type: str) -> bool:
    """Whether ``auth_config`` carries a value for any of the connector type's OAuth app fields."""
    return any(
        auth_config.get(field_name) or
        auth_config.get(field_name.replace("Id", "_id").replace("Secret", "_secret"))
        for field_name in _get_oauth_field_names_from_registry(connector_type)
    )


def _oauth_field_value(auth_config: dict[str, Any], field_name: str) -> object:
    """An OAuth field's value under its camelCase or snake_case name; None when empty or blank."""
    for name in (field_name, field_name.replace("Id", "_id").replace("Secret", "_secret")):
        value = auth_config.get(name)
        if isinstance(value, str):
            value = value.strip()
        if value:
            return value
    return None


def _has_required_oauth_credentials(auth_config: dict[str, Any], connector_type: str) -> bool:
    """Whether ``auth_config`` has a value for every OAuth app field the registry marks required.

    An app built from fewer would be linked half-filled, and the connector could still not start.
    """
    return all(
        _oauth_field_value(auth_config, field_name) is not None
        for field_name in _get_required_oauth_field_names_from_registry(connector_type)
    )


def _is_personal_scope(scope: str | None) -> bool:
    return (scope or "").strip().lower() == ConnectorScope.PERSONAL.value


def _may_link_oauth_app(app: dict[str, Any], *, user_id: str, connector_scope: str | None) -> bool:
    """An org app may be linked to any connector the caller can change; a personal app only to
    its owner's own personal connectors, so no one else can sign in with it."""
    owner = oauth_app_owner(app)
    return owner is None or (_is_personal_scope(connector_scope) and owner == user_id)


def _may_edit_oauth_app(
    app: dict[str, Any], *, user_id: str, org_id: str, is_admin: bool, connector_scope: str | None = None
) -> bool:
    """A personal app is changed only by its owner, an org app only by an admin of its org.

    Not from a personal connector, even an admin's: a save there makes the caller's own app,
    so it never switches the client of every other connector linked to the org app.
    """
    if app.get("orgId") != org_id:
        return False
    owner = oauth_app_owner(app)
    if owner is not None:
        return owner == user_id
    return is_admin and not _is_personal_scope(connector_scope)


async def _resolve_linkable_oauth_app(
    container: object,
    connector_type: str,
    org_id: str,
    app_id: str,
    config_service: ConfigurationService,
    *,
    user_id: str,
    connector_scope: str | None,
) -> dict[str, Any] | None:
    """The OAuth app ``app_id`` when the caller may link it to this connector, else None.

    An app the caller may not link answers exactly like one that does not exist, so a
    personal app's id can't be confirmed by anyone else.
    """
    app = await resolve_oauth_config(container, _get_oauth_config_path(connector_type), org_id, app_id, config_service)
    if app and _may_link_oauth_app(app, user_id=user_id, connector_scope=connector_scope):
        return app
    return None


def _sent_oauth_app_values(auth_config: dict[str, Any], connector_type: str) -> dict[str, Any]:
    """Each OAuth app field the request carries a value for, under its registry name."""
    values = {}
    for field_name in _get_oauth_field_names_from_registry(connector_type):
        value = _oauth_field_value(auth_config, field_name)
        if value is not None:
            values[field_name] = value
    return values


def _matching_oauth_app(
    apps: list[dict[str, Any]],
    name: str,
    org_id: str,
    owner_user_id: str | None,
    auth_config: dict[str, Any],
    connector_type: str,
) -> tuple[int | None, dict[str, Any] | None]:
    """The owner's app with this name and the client ID the request sends, with its index; (None, None) when none.

    Re-entering the same client (a connector created again after its delete, which keeps the app)
    then updates that app instead of failing on its name. Only the client ID decides, never a secret,
    and a type whose OAuth fields have no client ID never matches.
    """
    client_id = _sent_oauth_app_values(auth_config, connector_type).get(AuthFieldKeys.CLIENT_ID)
    if client_id is None:
        return None, None
    for idx, app in enumerate(apps):
        if (
            app.get(OAUTH_INSTANCE_NAME) == name
            and app.get("orgId") == org_id
            and oauth_app_owner(app) == owner_user_id
            and _oauth_field_value(app.get(OAuthConfigKeys.CONFIG) or {}, AuthFieldKeys.CLIENT_ID) == client_id
        ):
            return idx, app
    return None, None


# OAuth app fields that hold an address the server sends the client secret or tokens to.
_OAUTH_APP_ADDRESS_FIELDS = frozenset({
    AuthFieldKeys.INSTANCE_URL, AuthFieldKeys.AUTHORIZE_URL, AuthFieldKeys.TOKEN_URL, AuthFieldKeys.LOGIN_URL,
    AuthFieldKeys.INSTANCE_URL_ALT,
})


async def _require_public_oauth_app_addresses(auth_config: dict[str, Any], connector_type: str) -> None:
    """A personal app's addresses were typed by its owner and are called by this server, so each
    must be https and public. Checked here for a clear message; every call is held to the same
    rule again when it is made, against the address it connects to."""
    for name, value in _sent_oauth_app_values(auth_config, connector_type).items():
        if name not in _OAUTH_APP_ADDRESS_FIELDS:
            continue
        url = str(value).strip()
        if not url.lower().startswith("https://"):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"{name} must be an https:// address.",
            )
        try:
            await asyncio.to_thread(check_url_allowed, url, allow_private=False)
        except AddressNotAllowedError as e:
            raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=str(e)) from e  # user-written message


class _OAuthAppPlan(NamedTuple):
    """What a connector save that carries OAuth fields writes to an OAuth app."""

    # The app to update; None creates one.
    app_id: str | None
    name: str
    # Who a created app belongs to: the caller for a personal connector, None for the org.
    owner_user_id: str | None
    # The request only repeats an app the caller may link but not change: write nothing.
    keep_link: bool = False
    # Part of a new personal app's client: nothing is written until the rest comes.
    incomplete: bool = False


async def _plan_oauth_app_write(
    connector_type: str,
    auth_config: dict[str, Any],
    instance_name: str,
    user_id: str,
    org_id: str,
    *,
    is_admin: bool,
    config_service: ConfigurationService,
    oauth_config_id: str | None,
    connector_scope: str | None,
    require_complete: bool = False,
) -> _OAuthAppPlan:
    """Decide the OAuth app write for a save whose ``auth_config`` carries OAuth fields.

    Raises before anything is written: 409 for a name the app's owner already uses, and 400 for
    a personal app with fewer than its required fields when ``require_complete`` (a new
    connector, which would otherwise have nothing to sign in with).

    A personal app is built only from what the request sent, never from another app: an org app
    the caller may link but not change keeps its client secret to itself. Against such an app,
    only a complete client (every required field, the secret too) makes the caller's own app;
    anything less changes nothing and the link stays, as before people could add their own.
    """
    _check_oauth_app_urls(connector_type, auth_config)
    oauth_app_id = auth_config.get(OAuthConfigKeys.OAUTH_CONFIG_ID) or oauth_config_id
    # A failed read raises: read as empty, a named app looks gone and a second app is created (#6278).
    # An explicit replacement of an unreadable list reads it as absent (see _read_for_save).
    apps, _ = await _read_for_save(
        config_service, _get_oauth_config_path(connector_type), default=[], use_cache=False, raise_on_error=True
    )
    if not isinstance(apps, list):
        apps = []
    requested_name = (auth_config.get(OAUTH_INSTANCE_NAME) or "").strip()

    existing_index, existing = None, None
    if oauth_app_id:
        existing_index, existing = next(
            (
                (idx, app) for idx, app in enumerate(apps)
                if app.get("_id") == oauth_app_id and app.get("orgId") == org_id
            ),
            (None, None),
        )
    if existing is None:
        existing_index, existing = _matching_oauth_app(
            apps, requested_name or instance_name, org_id,
            user_id if _is_personal_scope(connector_scope) else None, auth_config, connector_type,
        )
        if existing is not None:
            oauth_app_id = existing.get("_id")
    # An app the caller may not link is treated as one that does not exist.
    if existing and not _may_link_oauth_app(existing, user_id=user_id, connector_scope=connector_scope):
        existing_index, existing = None, None
    if existing and not _may_edit_oauth_app(
        existing, user_id=user_id, org_id=org_id, is_admin=is_admin, connector_scope=connector_scope
    ):
        app_values = existing.get(OAuthConfigKeys.CONFIG) or {}
        sent = _sent_oauth_app_values(auth_config, connector_type)
        repeats_the_app = all(_oauth_field_value(app_values, name) == value for name, value in sent.items())
        if repeats_the_app or not _has_required_oauth_credentials(auth_config, connector_type):
            return _OAuthAppPlan(oauth_app_id, existing.get(OAUTH_INSTANCE_NAME, ""), oauth_app_owner(existing), keep_link=True)
        existing_index, existing = None, None

    if existing:
        owner = oauth_app_owner(existing)
        sent = _sent_oauth_app_values(auth_config, connector_type)
        new_client_id = sent.get(AuthFieldKeys.CLIENT_ID)
        if (
            new_client_id is not None
            and new_client_id != _oauth_field_value(existing.get(OAuthConfigKeys.CONFIG) or {}, AuthFieldKeys.CLIENT_ID)
            and not any(name in sent for name in _get_secret_oauth_field_names_from_registry(connector_type))
        ):
            # Else the writer pairs the new ID with the old client's secret: an app no one can sign in with.
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="A new client ID must be sent together with its client secret.",
            )
        existing_name = existing.get(OAUTH_INSTANCE_NAME, "")
        # No name in the request keeps the app's own.
        name = requested_name or existing_name or instance_name
        if requested_name and requested_name != existing_name:
            _check_oauth_name_conflict(apps, name, org_id, exclude_index=existing_index, owner_user_id=owner)
        if owner:
            await _require_public_oauth_app_addresses(auth_config, connector_type)
        return _OAuthAppPlan(oauth_app_id, name, owner)

    owner = user_id if _is_personal_scope(connector_scope) else None
    if owner and not _has_required_oauth_credentials(auth_config, connector_type):
        if not require_complete:
            return _OAuthAppPlan(None, "", owner, incomplete=True)
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="To use your own OAuth app, enter all of its OAuth fields, the client secret included.",
        )
    name = requested_name or instance_name
    _check_oauth_name_conflict(apps, name, org_id, owner_user_id=owner)
    if owner:
        await _require_public_oauth_app_addresses(auth_config, connector_type)
    return _OAuthAppPlan(None, name, owner)


class _OAuthAppSave(NamedTuple):
    """The OAuth app a connector save links, and whether this save wrote it."""

    app_id: str | None
    # False when the save only links an app as it is: a failed save then left no app of its own.
    written: bool


async def _handle_oauth_config_creation(
    connector_type: str,
    auth_config: dict[str, Any],
    instance_name: str,
    user_id: str,
    org_id: str,
    *,
    is_admin: bool,
    config_service: ConfigurationService,
    oauth_config_id: str | None,
    auth_type: str,
    base_url: str,
    logger: logging.Logger,
    connector_scope: str | None = None,
    attempted_app_ids: list[str] | None = None,
) -> _OAuthAppSave:
    """Create or update the OAuth app a connector save's OAuth fields describe.

    Returns the app ID to link: the named one when the request carries no OAuth fields or only
    repeats that app, the written one otherwise, or None when there is nothing to link (part of
    a new personal app's client, which waits on the connector for the rest). ``written`` says
    whether this call wrote the app. ``attempted_app_ids`` receives the id of the app it is about
    to write, before the write: a write that answers failure may still have landed.

    Raises:
        HTTPException: 500 when the store refused the save without raising. A failed store call raises its own error.
    """
    # Only OAUTH links an OAuth app (not OAUTH_ADMIN_CONSENT or others).
    if auth_type.upper() != AuthType.OAUTH:
        logger.debug(f"Skipping OAuth config creation for {connector_type} - authType is {auth_type}, not OAUTH")
        return _OAuthAppSave(None, written=False)

    oauth_app_id = auth_config.get(OAuthConfigKeys.OAUTH_CONFIG_ID) or oauth_config_id
    if not _has_oauth_credentials(auth_config, connector_type):
        logger.info(f"No OAuth credentials provided for {connector_type}; linking the named OAuth app, if any")
        return _OAuthAppSave(oauth_app_id, written=False)

    plan = await _plan_oauth_app_write(
        connector_type,
        auth_config,
        instance_name,
        user_id,
        org_id,
        is_admin=is_admin,
        config_service=config_service,
        oauth_config_id=oauth_config_id,
        connector_scope=connector_scope,
    )
    if plan.keep_link:
        logger.info(f"The request repeats the linked OAuth app for {connector_type}; nothing to write")
        return _OAuthAppSave(plan.app_id, written=False)
    if plan.incomplete:
        logger.info(f"Part of a new OAuth app's client for {connector_type}; nothing written until the rest comes")
        return _OAuthAppSave(None, written=False)
    written_app_id = await _create_or_update_oauth_config(
        connector_type=connector_type,
        auth_config=auth_config,
        instance_name=plan.name,
        user_id=user_id,
        org_id=org_id,
        is_admin=is_admin,
        config_service=config_service,
        base_url=base_url,
        oauth_app_id=plan.app_id,
        logger=logger,
        connector_scope=connector_scope,
        owner_user_id=plan.owner_user_id,
        attempted_app_ids=attempted_app_ids,
    )
    if not written_app_id:
        # Credentials were given, so None is a failed save (the helper logged why), not "no app wanted".
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to create/update OAuth configuration",
        )
    return _OAuthAppSave(written_app_id, written=True)


def _apply_confluence_optional_jira_scope(
    connector_type: str,
    auth_config: dict[str, Any],
    scopes: list[str],
) -> list[str]:
    """Add or remove read:jira-user based on Confluence Cloud includeJiraScope."""
    return apply_confluence_jira_scope(connector_type, auth_config, scopes)


# Set by the server: which org a linked OAuth app belongs to (worked out from the app
# by annotate_oauth_inheritance), the connector's type, which picks the registry
# defaults for that app, and its scope, which holds a person's own connector to public
# addresses. A value sent by the client is never stored.
_SERVER_SET_AUTH_FIELDS = frozenset({"inheritedFromOrgId", "orgId", "connectorType", "connectorScope"})


def _without_server_set_auth_fields(auth: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in auth.items() if key not in _SERVER_SET_AUTH_FIELDS}


def _mirror_shared_instance_url(auth: dict[str, Any], shared_oauth_config: dict[str, Any]) -> None:
    """Give a linked connector its shared OAuth app's ``instanceUrl`` (GitLab EE, ServiceNow).

    Sign-in goes to the app's host with the app's client secret, so the connector carries
    that host and no other: a value of its own is replaced, or dropped when the app has none.
    """
    shared_instance_url = (shared_oauth_config.get(OAuthConfigKeys.CONFIG) or {}).get(AuthFieldKeys.INSTANCE_URL)
    if shared_instance_url:
        auth[AuthFieldKeys.INSTANCE_URL] = shared_instance_url
    else:
        auth.pop(AuthFieldKeys.INSTANCE_URL, None)


def _mirror_shared_client_fields(
    auth: dict[str, Any],
    shared_oauth_config: dict[str, Any],
    connector_type: str,
    secret_fields: set[str],
) -> None:
    """Give a linked connector its app's non-secret OAuth values (its client ID).

    URLs and ``instanceUrl`` are set from the app elsewhere; secrets are never copied.
    """
    app_values = shared_oauth_config.get(OAuthConfigKeys.CONFIG) or {}
    skip = {AuthFieldKeys.AUTHORIZE_URL, AuthFieldKeys.TOKEN_URL, AuthFieldKeys.INSTANCE_URL} | secret_fields
    for field_name in _get_oauth_field_names_from_registry(connector_type):
        if field_name in skip:
            continue
        value = _oauth_field_value(app_values, field_name)
        if value is None:
            continue
        auth[field_name] = value
        alias = field_name.replace("Id", "_id").replace("Secret", "_secret")
        if alias != field_name:
            auth.pop(alias, None)


def _check_oauth_app_urls(connector_type: str, settings: dict[str, Any] | None) -> None:
    """Refuse an OAuth host off the provider's domain before it is saved: the token request
    sends the client secret there from the server."""
    try:
        check_salesforce_login_url_setting(connector_type, settings)
    except ValueError as e:
        detail = (
            SALESFORCE_INSTANCE_URL_ERROR if SALESFORCE_INSTANCE_URL_ERROR in e.args else SALESFORCE_LOGIN_URL_ERROR
        )
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=detail) from e
    try:
        check_oauth_url_settings(connector_type, settings)
    except ValueError as e:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=str(e)) from e  # user-written message


async def _link_to_shared_oauth_app(
    auth: dict[str, Any],
    connector_type: str,
    org_id: str,
    *,
    named_in_request: bool,
    container: Any,
    config_service: ConfigurationService,
    logger: logging.Logger,
    user_id: str,
    connector_scope: str | None,
) -> dict[str, Any] | None:
    """Make an OAuth connector's stored auth agree with the shared OAuth app it is linked to.

    The app's client secret is sent wherever these fields point, so the app decides them:
    its owning org and its ``instanceUrl`` replace what the connector had. Returns the app,
    or None when the connector is unlinked or a link saved earlier no longer resolves.
    A link named in this request must resolve, and be an app the caller may link.
    """
    oauth_config_id = auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
    if not oauth_config_id:
        return None
    shared_oauth_config = await _resolve_linkable_oauth_app(
        container, connector_type, org_id, oauth_config_id, config_service,
        user_id=user_id, connector_scope=connector_scope,
    )
    if shared_oauth_config:
        annotate_oauth_inheritance(auth, shared_oauth_config, org_id)
        _mirror_shared_instance_url(auth, shared_oauth_config)
    elif named_in_request:
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value,
            detail=f"OAuth config {oauth_config_id} not found or access denied"
        )
    return shared_oauth_config


class _OAuthAppWrite(NamedTuple):
    """What a full settings save wrote to an OAuth app."""

    app_id: str
    created: bool
    # Whether the app now holds a different client from the one the connector signed in with.
    client_changed: bool


async def _full_save_oauth_app(
    *,
    incoming_auth: dict[str, Any],
    stored_auth: dict[str, Any],
    connector_type: str,
    instance: dict[str, Any],
    user_id: str,
    org_id: str,
    is_admin: bool,
    config_service: ConfigurationService,
    container: object,
    base_url: str,
    logger: logging.Logger,
    attempted_app_ids: list[str] | None = None,
) -> _OAuthAppWrite | None:
    """The OAuth app a full settings save links, written as ``PUT /config/auth`` writes it.

    An admin's save writes the org's apps; a person saving their own personal connector writes
    their own app, built only from what they sent and from an app they may change.

    Returns what was written, or None when the save writes no OAuth app. ``attempted_app_ids``
    receives the id of the app about to be written (see ``_handle_oauth_config_creation``).

    A sent value changes nothing when it repeats what the connector already holds: the
    linked app's value, or an older copy still stored on the connector. So a GET-then-PUT
    round trip, with the secret sent back as the mask or in full, writes no app.

    Changed values update the app only when the request names it in ``auth.oauthConfigId``,
    and only the fields that changed. Otherwise a new app is created and linked, because an
    app the request did not name may be shared by other connectors, which would all switch
    credentials while only this one is signed out. A new app takes every value the request
    did not change from the linked app, never from an older copy on the connector.
    """
    auth_type = instance.get("authType", "").upper()
    secret_fields = _get_secret_oauth_field_names_from_registry(connector_type)
    placeholders = _placeholder_oauth_urls(connector_type)

    def _values(auth: dict[str, Any]) -> dict[str, Any]:
        """Each OAuth field once, under its registry name; a placeholder URL counts as absent."""
        values = {}
        for field_name in _get_oauth_field_names_from_registry(connector_type):
            value = _oauth_field_value(auth, field_name)
            if value is not None and placeholders.get(field_name) != value:
                values[field_name] = value
        return values

    sent = _values(incoming_auth)
    # What the request typed: a secret sent back as the mask is not retyped.
    typed = {name: value for name, value in sent.items() if value != REDACTED_PLACEHOLDER}
    stored = _values(stored_auth)
    named_app_id = incoming_auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
    current_app_id = named_app_id or stored_auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID)

    current_app: dict[str, Any] | None = None
    if current_app_id:
        # A copy: the write below may change the stored entry in place.
        current_app = copy.deepcopy(await _resolve_linkable_oauth_app(
            container, connector_type, org_id, current_app_id, config_service,
            user_id=user_id, connector_scope=instance.get("scope"),
        ))
        if named_app_id and not current_app:
            # The link step answers a named app that does not resolve with a 404.
            return None
        app_values = _values((current_app or {}).get(OAuthConfigKeys.CONFIG) or {})
        changed = {
            name: value for name, value in sent.items()
            if value != app_values.get(name) and value != stored.get(name)
        }
        if not changed:
            return None
        if AuthFieldKeys.CLIENT_ID in changed and not any(name in sent for name in secret_fields):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="A new client ID must be sent together with its client secret.",
            )
        # Values the request did not change come from the linked app, when it still exists.
        unchanged = app_values if current_app else stored
        if reuses_secret_for_new_destination(
            typed, unchanged, {k: (current_app or {}).get(k) for k in OAUTH_DESTINATION_KEYS}
        ):
            raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=CREDENTIAL_REENTRY_MESSAGE)
    else:
        if not sent:
            return None
        changed = sent
        unchanged = stored
    # The client the connector's tokens were issued to: its app's, or its own inline one.
    signed_in_with = unchanged
    # Taking the rest from an org app the caller may not change, or from a copy of its values
    # left on the connector, would put the org's client secret in a person's own app.
    if current_app is not None and not _may_edit_oauth_app(
        current_app, user_id=user_id, org_id=org_id, is_admin=is_admin, connector_scope=instance.get("scope")
    ):
        if not _has_required_oauth_credentials(sent, connector_type):
            # Less than a whole client of their own: the linked app stays as it is.
            return None
        named_app_id = None
        changed, unchanged = sent, {}
    elif current_app is None and current_app_id and _is_personal_scope(instance.get("scope")):
        # A link that no longer resolves may have left an app's values on the connector. Values
        # on a connector that was never linked were typed on it, so they may complete the client.
        changed, unchanged = sent, {}

    if named_app_id:
        # Only what changed, so a value echoed from an older copy cannot reach a shared app.
        # A secret typed again equals the app's, so it is not in `changed`, but the app's own
        # save must still see it was typed.
        retyped = {name: typed[name] for name in secret_fields if name in typed}
        app_auth: dict[str, Any] = {**changed, **retyped, OAuthConfigKeys.OAUTH_CONFIG_ID: named_app_id}
        if AuthFieldKeys.CLIENT_ID in changed:
            # A new client ID goes with the secret sent for it, even one equal to the old secret.
            app_auth.update({name: sent[name] for name in secret_fields if name in sent})
    else:
        app_auth = {**unchanged, **changed}
    if incoming_auth.get(OAUTH_INSTANCE_NAME):
        app_auth[OAUTH_INSTANCE_NAME] = incoming_auth[OAUTH_INSTANCE_NAME]
    if not named_app_id and not _has_required_oauth_credentials(app_auth, connector_type):
        if not current_app_id:
            # Part of a new app's values: they wait on the connector for the rest.
            return None
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=(
                "To replace this connector's OAuth app, send every required OAuth field "
                "together, or name the app to change in auth.oauthConfigId."
            ),
        )

    saved = await _handle_oauth_config_creation(
        connector_type=connector_type,
        auth_config=app_auth,
        instance_name=instance.get("name", f"{connector_type} Connector"),
        user_id=user_id,
        org_id=org_id,
        is_admin=is_admin,
        config_service=config_service,
        oauth_config_id=None,
        auth_type=auth_type,
        base_url=base_url,
        logger=logger,
        connector_scope=instance.get("scope"),
        attempted_app_ids=attempted_app_ids,
    )
    app_id = saved.app_id
    if not app_id:
        logger.error("Failed to create or update the OAuth app from the connector's client credentials")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to create/update OAuth configuration"
        )
    now_holds = {**unchanged, **changed}
    client_changed = any(
        now_holds.get(name) != signed_in_with.get(name) for name in {*now_holds, *signed_in_with}
    )
    return _OAuthAppWrite(app_id, saved.written and app_id != named_app_id, client_changed)


_CREATED_BUT_NOT_SAVED = (
    "The connector was created, but its settings were not saved. Open it to finish setting it up, or delete it."
)


def _created_but_not_saved() -> HTTPException:
    """The 500 of a create that left its connector behind. Not ``retry_safe``, so the request log's hand-over keeps it a 500
    when an outage caused it: a 503 says to send the create again, which would answer "name already used"."""
    error = HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=_CREATED_BUT_NOT_SAVED)
    error.retry_safe = False  # type: ignore[attr-defined]
    return error


_APP_KEPT = "Its OAuth app was saved: pick that app when you try again."
_APP_MAYBE_SAVED = "Its OAuth app may have been saved: check the app list before you try again."


@dataclass
class _SavedApp:
    """The OAuth app a settings save wrote or may have written. As on create (see ``_CreateUndo``), a save that then
    fails keeps it: taking it back could undo a concurrent edit (the store has no compare-and-set), or unlink a
    connector whose settings did land although the store answered failure. The error names it instead, else the
    retry's "app name already exists" is the first sign of it."""

    # The app the request named; an attempted write under another id is a new app.
    named_app_id: str | None = None
    created_app_id: str | None = None
    # Recorded before the write: a write that answers failure may have landed.
    attempted_app_ids: list[str] = dataclass_field(default_factory=list)

    def explain(self, error: HTTPException) -> HTTPException:
        """``error``, naming the app this save left behind, if any."""
        if self.created_app_id:
            note = _APP_KEPT
        elif any(app_id != self.named_app_id for app_id in self.attempted_app_ids):
            note = _APP_MAYBE_SAVED
        else:
            return error
        if not isinstance(error.detail, str):
            return error
        return HTTPException(status_code=error.status_code, detail=f"{error.detail} {note}", headers=error.headers)


def _create_failure_detail(*, settings_not_saved: bool, app_kept: bool, app_maybe_saved: bool) -> str | None:
    """What a create that failed after its instance write, and took it back, answers, or None to answer the failure's own
    error. An app the create saved or may have saved is named (else the retry's "app name already exists" is the first
    sign of it). A create whose rollback stopped answers ``_created_but_not_saved`` instead."""
    if settings_not_saved:
        return "The connector's settings could not be saved, so it was not created. " + (_APP_KEPT if app_kept else "Try again.")
    if app_kept:
        return f"The connector could not be created. {_APP_KEPT}"
    if app_maybe_saved:
        return f"The connector could not be created. {_APP_MAYBE_SAVED}"
    return None


@dataclass
class _CreateUndo:
    """What a connector create wrote after its instance, taken back newest first when a later step fails: its config, then
    the instance. OAuth apps are left as they are: a new one may already be linked by another connector, and the store has
    no compare-and-set to put back an updated one without overwriting a concurrent edit."""

    connector_id: str
    org_id: str
    created_app_id: str | None = None
    # The app the OAuth app write was about to save, recorded before it: a write that answers failure may have landed.
    attempted_app_ids: list[str] = dataclass_field(default_factory=list)
    # Set just before the config write, whose failed answer may follow a write that landed.
    config_path: str | None = None

    async def run(
        self, registry: ConnectorRegistry, config_service: ConfigurationService, logger: logging.Logger,
    ) -> bool:
        """True when the instance is gone. Stops at the first step it cannot undo and logs that once: the instance then
        stays for the admin to finish or delete, so the answer stays true and the connector's config is never left without
        it."""
        step = "config"
        try:
            if self.config_path and not await delete_config_confirmed(config_service, self.config_path):
                raise OAuthStoreUnavailableError("The connector's settings could not be deleted")
            step = "instance"
            await registry.discard_connector_instance(self.connector_id, self.org_id)
        except Exception as e:
            log_failure(logger, "connector.route.failed", e, include_error_text=False, op="rollback", step=step,
                        connector_id=self.connector_id)
            return False
        return True


async def _prepare_connector_config(
    config: dict[str, Any],
    connector_type: str,
    scope: str,
    oauth_config_id: str | None,
    metadata: dict[str, Any],
    selected_auth_type: str,
    user_id: str,
    org_id: str,
    *,
    is_admin: bool,
    config_service: ConfigurationService,
    base_url: str,
    logger: logging.Logger,
    container: Any = None,
) -> dict[str, Any]:
    """
    Prepare connector configuration for storage in etcd.

    Args:
        config: Raw configuration from request
        connector_type: Type of connector
        scope: Connector scope (personal/team)
        oauth_config_id: OAuth config ID if applicable
        metadata: Connector metadata from registry
        selected_auth_type: Selected authentication type
        user_id: User ID
        org_id: Organization ID
        is_admin: Whether user is admin
        config_service: Configuration service instance
        base_url: Base URL for OAuth redirects
        logger: Logger instance
        container: DI container

    Returns:
        Prepared configuration dictionary
    """
    # ============================================================
    # 1. Filter OAuth Credential Fields from Auth Config
    # Only filter for OAUTH type - other auth types need these fields
    # ============================================================
    auth_config_clean = {}
    if config and config.get(OAuthConfigKeys.AUTH):
        auth_config_raw = _without_server_set_auth_fields(config.get(OAuthConfigKeys.AUTH, {}))
        auth_type = selected_auth_type.upper() if selected_auth_type else AuthType.NONE

        if auth_type == AuthType.OAUTH:
            # Strip only OAuth fields marked ``is_secret=True`` (e.g. ``clientSecret``).
            # Non-secret OAuth fields (``instanceUrl``, ``clientId``, provider URLs)
            # must stay on the instance config — runtime code (token refresh, API
            # clients for self-managed connectors like GitLab EE / ServiceNow) reads
            # them from here.
            secret_oauth_field_names = _get_secret_oauth_field_names_from_registry(connector_type)
            auth_config_clean = {
                key: value
                for key, value in auth_config_raw.items()
                if key not in secret_oauth_field_names
            }
        else:
            # For non-OAUTH auth types, keep all fields as they may be needed
            # (e.g., clientId/clientSecret for OAUTH_ADMIN_CONSENT, API_TOKEN, etc.)
            auth_config_clean = auth_config_raw.copy()

    prepared_config = {
        "auth": auth_config_clean,
        "sync": config.get("sync", {}) if config else {},
        "filters": config.get("filters", {}) if config else {},
        "credentials": None,
        "oauth": None,
    }

    # ============================================================
    # 2. Fetch and Reference OAuth Config if Provided
    # ============================================================
    shared_oauth_config = None
    if not oauth_config_id and (selected_auth_type or "").upper() == AuthType.OAUTH:
        # The connector form sends the link inside ``auth``, not at the top level.
        oauth_config_id = auth_config_clean.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
    if oauth_config_id:
        shared_oauth_config = await _resolve_linkable_oauth_app(
            container, connector_type, org_id, oauth_config_id, config_service,
            user_id=user_id, connector_scope=scope,
        )

        if not shared_oauth_config:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=f"OAuth config {oauth_config_id} not found or access denied"
            )

        # Store only reference, not sensitive credentials
        if OAuthConfigKeys.AUTH not in prepared_config:
            prepared_config[OAuthConfigKeys.AUTH] = {}
        prepared_config[OAuthConfigKeys.AUTH][OAuthConfigKeys.OAUTH_CONFIG_ID] = oauth_config_id

        annotate_oauth_inheritance(prepared_config[OAuthConfigKeys.AUTH], shared_oauth_config, org_id)
        logger.info(f"Referenced OAuth config {oauth_config_id}")

    # ============================================================
    # 3. Add Auth Metadata from Registry
    # ============================================================
    prepared_config[OAuthConfigKeys.AUTH]["connectorType"] = connector_type

    auth_type = selected_auth_type.upper() if selected_auth_type else AuthType.NONE
    auth_metadata = metadata.get(OAuthConfigKeys.CONFIG, {}).get(OAuthConfigKeys.AUTH, {})
    auth_schemas = auth_metadata.get(ConnectorRegistryAuthMetadataKeys.SCHEMAS, {})
    selected_auth_schema = (auth_schemas.get(auth_type, {}) if auth_type != AuthType.NONE else {})
    registry_oauth_config = (auth_metadata.get(ConnectorRegistryAuthMetadataKeys.OAUTH_CONFIGS) or {}).get(auth_type, {})

    # Add OAuth infrastructure fields for OAUTH type
    # Only authorizeUrl and tokenUrl: use etcd when present, else registry
    if auth_type == AuthType.OAUTH:
        if shared_oauth_config:
            authorize_url = shared_oauth_config.get(AuthFieldKeys.AUTHORIZE_URL, "") or registry_oauth_config.get(AuthFieldKeys.AUTHORIZE_URL, "")
            token_url = shared_oauth_config.get(AuthFieldKeys.TOKEN_URL, "") or registry_oauth_config.get(AuthFieldKeys.TOKEN_URL, "")
        else:
            authorize_url = registry_oauth_config.get(AuthFieldKeys.AUTHORIZE_URL, "")
            token_url = registry_oauth_config.get(AuthFieldKeys.TOKEN_URL, "")

        scopes = _apply_confluence_optional_jira_scope(
            connector_type,
            auth_config_clean,
            list(registry_oauth_config.get("scopes", [])),
        )

        redirect_uri = selected_auth_schema.get(AuthFieldKeys.REDIRECT_URI, "")
        if redirect_uri:
            oauth_base_url = await resolve_oauth_base_url(config_service, base_url)
            redirect_uri = f"{oauth_base_url}/{redirect_uri}"

        prepared_config[OAuthConfigKeys.AUTH].update({
            AuthFieldKeys.AUTHORIZE_URL: authorize_url,
            AuthFieldKeys.TOKEN_URL: token_url,
            OAuthConfigKeys.SCOPES: scopes,
            AuthFieldKeys.REDIRECT_URI: redirect_uri
        })

        if shared_oauth_config:
            _mirror_shared_instance_url(prepared_config[OAuthConfigKeys.AUTH], shared_oauth_config)

    # Store auth type and connector scope
    prepared_config[OAuthConfigKeys.AUTH].update({
        "authType": auth_type,
        "connectorScope": scope
    })

    return prepared_config


@router.post("/api/v1/connectors/", dependencies=[Depends(require_interactive_session_except(_CONNECTOR_CREATE_ALLOWED, _EMPTY_CONFIG_AUTH_OK)), Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE)), Depends(refuse_new_source_with_connection_limit)])
async def create_connector_instance(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider)
) -> dict[str, Any]:
    """
    Create a new connector instance.

    Request body should contain:
    - connector_type: Type of connector (from registry)
    - instance_name: Name for this instance
    - config: Initial configuration (auth, sync, filters)

    Args:
        request: FastAPI request object
        graph_provider: Injected graph DB provider

    Returns:
        Dictionary with created instance details including connector_id

    Raises:
        HTTPException: 400 for invalid data, 404 if connector type not found
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry

    try:
        # ============================================================
        # 1. Authentication & Parse Request Body
        # ============================================================
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        is_admin = is_request_admin(request)
        config_service = resolve_config_service(container, org_id)

        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )

        body = await read_json_object(request)
        connector_type = body.get(ConnectorRequestKeys.CONNECTOR_TYPE)
        instance_name = text_field(body, ConnectorRequestKeys.INSTANCE_NAME)
        config = _trim_connector_config(body.get(ConnectorRequestKeys.CONFIG, {})) if body.get(ConnectorRequestKeys.CONFIG) else {}
        if isinstance(config, dict):
            # A null auth on create means no auth section yet.
            _require_auth_is_object(config.get(OAuthConfigKeys.AUTH), allow_null=True)
        oauth_config_id = body.get(ConnectorRequestKeys.OAUTH_CONFIG_ID)
        selected_auth_type = body.get(ConnectorRequestKeys.AUTH_TYPE)
        base_url = body.get(ConnectorRequestKeys.BASE_URL, "")
        scope = (text_field(body, ConnectorRequestKeys.SCOPE) or ConnectorScope.PERSONAL.value).lower()

        # ============================================================
        # 2. Validate Request Parameters
        # ============================================================
        if not connector_type or not instance_name:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="connector_type and instance_name are required"
            )

        if scope not in [ConnectorScope.PERSONAL.value, ConnectorScope.TEAM.value]:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Invalid scope. Must be 'personal' or 'team'"
            )

        # ============================================================
        # 3. Verify Connector Type & Get Metadata
        # ============================================================
        metadata = await connector_registry.get_connector_metadata(connector_type)
        if not metadata:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=f"Connector type '{connector_type}' not found in registry"
            )

        # ============================================================
        # 4. Beta Connector Validation
        # ============================================================
        account_type = None
        try:
            account_type = await graph_provider.get_account_type(org_id)
        except Exception as e:
            logger.debug(f"Could not get account type: {e}")

        normalized_connector_type = connector_registry._normalize_connector_name(connector_type)
        beta_names = connector_registry._get_beta_connector_names()
        is_beta_connector = normalized_connector_type in beta_names

        if is_beta_connector and account_type and account_type.lower() in ['enterprise', 'business'] and scope == ConnectorScope.TEAM.value:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail=f"Beta connector '{connector_type}' cannot be created for team scope in enterprise accounts."
            )

        await check_beta_connector_access(connector_type, request)
        if is_custom_source({"type": connector_type}):
            await _check_custom_source_create(request, connector_type, body, org_id)

        # ============================================================
        # 5. Validate Scope & Permissions
        # ============================================================
        supported_scopes = metadata.get("scope", [ConnectorScope.PERSONAL])
        if scope not in supported_scopes:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"Connector '{connector_type}' does not support scope '{scope}'"
            )

        if scope == ConnectorScope.TEAM.value and not is_admin:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only administrators can create team connectors"
            )

        # ============================================================
        # 6. Validate & Determine Auth Type
        # ============================================================
        supported_auth_types = metadata.get("supportedAuthTypes", [])

        if not selected_auth_type:
            selected_auth_type = supported_auth_types[0] if supported_auth_types else AuthType.NONE
            logger.info(f"Using auto-selected auth type: {selected_auth_type}")

        # Validate auth type compatibility
        if (
            supported_auth_types
            and selected_auth_type not in supported_auth_types
            and not (selected_auth_type.upper() == AuthType.NONE and len(supported_auth_types) == 0)
        ):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"Auth type '{selected_auth_type}' is not supported. Supported: {', '.join(supported_auth_types)}"
            )

        # ============================================================
        # 7. Pre-validate OAuth Config (if applicable)
        # ============================================================
        # Before the connector instance exists, so a refused OAuth app choice, or an app list that
        # can't be read, leaves nothing that blocks a same-name retry. Members only reach here for
        # personal connectors (team ones are refused above), and their client credentials become
        # their own personal app.
        if selected_auth_type and selected_auth_type.upper() == AuthType.OAUTH:
            await _validate_oauth_app_before_creation(
                connector_type,
                config,
                oauth_config_id,
                instance_name,
                user_id,
                org_id,
                is_admin=is_admin,
                connector_scope=scope,
                config_service=config_service,
                container=container,
            )

        if config and isinstance(config.get(OAuthConfigKeys.AUTH), dict):
            _require_valid_auth_config(connector_type, config[OAuthConfigKeys.AUTH], scope=scope, auth_type=selected_auth_type)
        # Before the instance exists, so a refused save leaves nothing behind.
        # The auth type the instance gets is the body's, not a field of its auth section.
        create_auth = _auth_section(config)
        _reject_auth_the_connector_refuses(
            connector_type, {**create_auth, "authType": selected_auth_type} if create_auth else None, None, scope=scope,
        )
        # Filters can arrive with the new connector too: the same Exclude Paths admission as on every save (a new connector
        # has no stored value, so every entry is judged).
        if isinstance(config, dict):
            create_problems = exclude_path_problems(_saved_sync_values(config), {}) + entry_problems(
                _saved_sync_values(config), {}, nested=entries_nested(connector_type),
            )
            if create_problems:
                raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=create_problems[0])
            if entries_awaiting_lookup(_saved_sync_values(config)):
                # The repositories are looked up on save, which needs a signed-in connector; a new one has none, and an entry stored as typed
                # (with an id the client wrote) would never be checked again.
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail="Create the connector and sign in before adding pinned revisions or include paths: the repositories are looked up when they are saved.",
                )
            _require_filter_sections_are_objects(config.get("filters"), connector_type)
            _settle_filter_rows(config, None, connector_type)      # every row must be one the run can read

        # Before the instance exists, so a refused mode leaves nothing behind. ``configured``: what the request
        # itself brought, the default mode aside.
        configured = bool(config)
        mode = None
        if isinstance(config, dict):
            mode = new_connector_mode(metadata, config)

        # ============================================================
        # 8. Create Connector Instance in Database
        # ============================================================
        try:
            instance = await connector_registry.create_connector_instance_on_configuration(
                connector_type=connector_type,
                instance_name=instance_name,
                scope=scope,
                created_by=user_id,
                org_id=org_id,
                is_admin=is_admin,
                selected_auth_type=selected_auth_type,
                raise_on_error=True,
            )
        except ValueError as e:
            # The admin's input (a taken name, an unknown type): answered with a 400, not a fault.
            logger.warning("create_connector_instance rejected: %s", e)
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=_setup_failure_message(e)
            ) from e
        except PersonalConnectorCapUnavailableError as e:
            logger.error("create_connector_instance could not check the personal connector cap: %s", e, exc_info=True)
            raise HTTPException(
                status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value,
                detail=PERSONAL_CAP_CHECK_FAILED
            ) from e
        except ConnectorInstanceNotDeletedError as e:
            # The instance write failed part way and its node could not be removed (logged by the registry).
            raise _created_but_not_saved() from e

        if not instance:
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail="Failed to create connector instance"
            )

        connector_id = instance.get("_key")
        undo = _CreateUndo(connector_id, org_id)
        named_app_id: str | None = None  # the OAuth app the request names; an app the create saves under another id is new

        # ============================================================
        # 9. Save the OAuth App and Store Initial Configuration
        # ============================================================
        # Everything after the instance write: a failure takes this request's writes back, so a retry can reuse the name.
        try:
            if config or oauth_config_id:
                logger.debug(f"Storing initial config for instance {connector_id}")

                # Client credentials become an OAuth app: the org's from an admin on a team
                # connector, the caller's own on a personal one.
                if config and config.get(OAuthConfigKeys.AUTH):
                    logger.debug(f"Auth config provided, attempting OAuth config creation/update for {connector_type}")
                    logger.debug(f"Auth config keys: {list(config.get(OAuthConfigKeys.AUTH, {}).keys())}")
                    logger.debug(f"Connector authType: {selected_auth_type}")

                    named_app_id = config[OAuthConfigKeys.AUTH].get(OAuthConfigKeys.OAUTH_CONFIG_ID) or oauth_config_id
                    saved = await _handle_oauth_config_creation(
                        connector_type=connector_type,
                        auth_config=config.get(OAuthConfigKeys.AUTH),
                        instance_name=instance_name,
                        user_id=user_id,
                        org_id=org_id,
                        is_admin=is_admin,
                        config_service=config_service,
                        oauth_config_id=oauth_config_id,
                        auth_type=selected_auth_type,
                        base_url=base_url,
                        logger=logger,
                        connector_scope=scope,
                        attempted_app_ids=undo.attempted_app_ids,
                    )

                    if saved.written and saved.app_id != named_app_id:
                        undo.created_app_id = saved.app_id
                    if saved.app_id:
                        oauth_config_id = saved.app_id
                        config[OAuthConfigKeys.AUTH][OAuthConfigKeys.OAUTH_CONFIG_ID] = saved.app_id
                        logger.debug(f"OAuth config created/updated for connector {connector_id}")
                    else:
                        logger.debug(f"No OAuth config created for connector {connector_id} (credentials not provided or existing ID used)")
                else:
                    logger.debug(f"No auth config provided for {connector_id}")

                # Prepare configuration for storage
                config_path = _get_config_path_for_instance(connector_id)
                prepared_config = await _prepare_connector_config(
                    config=config,
                    connector_type=connector_type,
                    scope=scope,
                    oauth_config_id=oauth_config_id,
                    metadata=metadata,
                    selected_auth_type=selected_auth_type or AuthType.NONE,
                    user_id=user_id,
                    org_id=org_id,
                    is_admin=is_admin,
                    config_service=config_service,
                    base_url=base_url,
                    logger=logger,
                    container=container,
                )

                undo.config_path = config_path
                await config_service.update_config(config_path, lambda _current: prepared_config)
                logger.info(f"Stored initial config for instance {connector_id}")
                await _store_config_action_items(request, connector_type, connector_id, _auth_section(prepared_config), logger)
        except Exception as failure:
            if not await undo.run(connector_registry, config_service, logger):
                raise _created_but_not_saved() from failure
            detail = _create_failure_detail(
                settings_not_saved=bool(undo.config_path) and isinstance(failure, (OAuthStoreUnavailableError, ConfigStoreUnavailable)),
                app_kept=bool(undo.created_app_id),
                app_maybe_saved=any(app_id != named_app_id for app_id in undo.attempted_app_ids),
            )
            if detail:
                raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=detail) from failure
            raise

        if mode == ACCESS_MODE_WORKSPACE:
            await tell_of_workspace_access(
                container, {"type": connector_type, "name": instance_name, "scope": scope},
                connector_id=connector_id, actor_id=user_id, org_id=org_id,
            )

        # ============================================================
        # 10. Return Success Response
        # ============================================================
        logger.info(
            f"Created connector '{instance_name}' ({connector_type}) "
            f"with scope '{scope}' for user {user_id}"
        )
        if is_custom_source({"type": connector_type}):
            from app.connectors.sources.custom_source.doors import open_soon

            # The people who were here before the source: nobody reads it until they are opened.
            open_soon(build_graph_data_store(logger, graph_provider, org_id), container.config_service(), org_id)

        return {
            "success": True,
            "connector": {
                "connectorId": connector_id,
                "connectorType": connector_type,
                "instanceName": instance_name,
                "created": True,
                "scope": scope,
                "createdBy": user_id,
                "isAuthenticated": False,
                "isConfigured": configured
            },
            "message": "Connector instance created successfully."
        }

    except HTTPException:
        raise
    except Exception as e:
        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="create")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("set up this connector")
        ) from e


# Node looks the connector up here before crawl-schedule, toggle and resync actions, under those routes' scopes.
# A custom source's push clients. Node makes and revokes them; which of them a source accepts is kept here.
_PUSH_CREDENTIALS = "/api/v1/connectors/{connector_id}/ingest-admin/credentials"


async def _push_credentials(
    request: Request, call: Callable[[], Awaitable[object]], *, binds: bool = False,
) -> object:
    # With the feature off an admin still sees and revokes the credentials; none is bound.
    if binds:
        refuse_where_not_offered()
    if binds and not await is_custom_sources_enabled(request.app.container.config_service(), on_unreadable="raise"):
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Not Found")
    try:
        return await call()
    except credentials.Refused as e:
        status, _retryable = contract.REQUEST_CODES[e.code]
        raise HTTPException(status_code=status, detail={"reasonCode": e.code, "message": e.message}) from None


@router.get(_PUSH_CREDENTIALS, dependencies=[
    Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.CONNECTOR_READ)),
])
async def list_push_credentials(
    connector_id: str, request: Request, graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict[str, Any]:
    return {"clientIds": await _push_credentials(request, lambda: credentials.listed(
        graph_provider, request.state.user, connector_id, is_admin=is_request_admin(request),
    ))}


@router.put(_PUSH_CREDENTIALS + "/{client_id}", dependencies=[
    Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE)),
])
async def bind_push_credential(
    connector_id: str, client_id: str, request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict[str, Any]:
    return {"replaced": await _push_credentials(request, lambda: credentials.attach(
        graph_provider, request.state.user, connector_id, client_id, is_admin=is_request_admin(request),
    ), binds=True)}


@router.delete(_PUSH_CREDENTIALS + "/{client_id}", status_code=HttpStatusCode.NO_CONTENT.value, dependencies=[
    Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.CONNECTOR_DELETE)),
    Depends(require_connector_not_locked),
])
async def unbind_push_credential(
    connector_id: str, client_id: str, request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> None:
    await _push_credentials(request, lambda: credentials.detach(
        graph_provider, request.state.user, connector_id, client_id, is_admin=is_request_admin(request),
    ))


# Bounds the connector's two graph reads (its document and its app->org edge) so a hung store answers 503 + Retry-After
# before Node's sync-toggle pre-read (CONNECTOR_TOGGLE_READ_TIMEOUT_MS, 15 s) gives up with its 504. On PostgreSQL the
# cancelled unit waits ABORT_TIMEOUT_S (5 s) for its rollback, so a hung store answers at about 13 s: 2 s margin.
# shortcut: a second copy of code_graph's deadline guard with no env knob; fold it into a shared deadline helper with an
# env knob once one exists.
_VIEW_READ_S = 8.0


@router.get("/api/v1/connectors/{connector_id}", dependencies=[Depends(require_scopes(
    OAuthScopes.CONNECTOR_READ,
    OAuthScopes.KB_WRITE,
    OAuthScopes.CONNECTOR_WRITE,
    OAuthScopes.CONNECTOR_SYNC,
    OAuthScopes.CRAWL_READ,
    OAuthScopes.CRAWL_WRITE,
    OAuthScopes.CRAWL_DELETE,
)), Depends(keep_connector_inside_connection)])
async def get_connector_instance(
    connector_id: str,
    request: Request
) -> dict[str, Any]:
    """
    Get a specific connector instance by its key.

    Args:
        connector_id: Unique instance key (_key)
        request: FastAPI request object

    Returns:
        Dictionary with instance details

    Raises:
        HTTPException: 404 if instance not found
    """
    connector_registry = request.app.state.connector_registry
    container = request.app.container
    logger = container.logger()
    logger.info("Getting connector instance")
    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")
    is_admin = is_request_admin(request)

    try:
        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )

        guard = asyncio.timeout(_VIEW_READ_S)
        try:
            # The store's own limit ends a second after the guard: a store-side timeout is a plain error the registry reads as
            # "no connector", which would answer 404 for an outage.
            with store_deadline(time.monotonic() + _VIEW_READ_S + 1.0):
                async with guard:
                    connector = await connector_registry.get_connector_instance_for_view(
                        connector_id=connector_id,
                        user_id=user_id,
                        org_id=org_id,
                        is_admin=is_admin
                    )
        except TimeoutError as exc:
            if not guard.expired():
                raise  # a step's own timeout, not this bound
            log_failure(logger, "connector.graph_deadline_exceeded", exc, include_error_text=False,
                        level=logging.WARNING, deadline_s=_VIEW_READ_S)
            raise HTTPException(status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=DATABASE_UNREACHABLE,
                                headers={"Retry-After": "5"}) from None

        if not connector:
            logger.info(f"Connector instance {connector_id} not found or access denied")
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )

        connector_type = connector.get("type", "")
        await check_beta_connector_access(connector_type, request)

        # Merge stored config auth: only authorizeUrl and tokenUrl (preserve scopes/redirectUri from registry)
        config_service = resolve_config_service(container, org_id)
        config_path = _get_config_path_for_instance(connector_id)
        try:
            stored_config = await config_service.get_config(config_path)
            if stored_config and stored_config.get(OAuthConfigKeys.AUTH):
                auth = stored_config[OAuthConfigKeys.AUTH]
                # The registry hands out its own metadata dicts; copy before adding this
                # instance's URLs so they do not become every connector's defaults.
                connector[ConnectorRequestKeys.CONFIG] = copy.deepcopy(connector.get(ConnectorRequestKeys.CONFIG) or {})
                if OAuthConfigKeys.AUTH not in connector[ConnectorRequestKeys.CONFIG]:
                    connector[ConnectorRequestKeys.CONFIG][OAuthConfigKeys.AUTH] = {}
                connector[ConnectorRequestKeys.CONFIG][OAuthConfigKeys.AUTH][AuthFieldKeys.AUTHORIZE_URL] = auth.get(AuthFieldKeys.AUTHORIZE_URL, "")
                connector[ConnectorRequestKeys.CONFIG][OAuthConfigKeys.AUTH][AuthFieldKeys.TOKEN_URL] = auth.get(AuthFieldKeys.TOKEN_URL, "")

                auth_type = connector.get(ConnectorRequestKeys.AUTH_TYPE, AuthType.OAUTH)
                oauth_configs = connector[ConnectorRequestKeys.CONFIG][OAuthConfigKeys.AUTH].get("oauthConfigs") or {}
                if auth_type not in oauth_configs:
                    oauth_configs[auth_type] = {}
                oauth_configs[auth_type][AuthFieldKeys.AUTHORIZE_URL] = auth.get(AuthFieldKeys.AUTHORIZE_URL, "")
                oauth_configs[auth_type][AuthFieldKeys.TOKEN_URL] = auth.get(AuthFieldKeys.TOKEN_URL, "")
                connector[ConnectorRequestKeys.CONFIG][OAuthConfigKeys.AUTH]["oauthConfigs"] = oauth_configs
        except SecretUnavailable:
            raise
        except Exception as e:
            logger.error(f"Error merging stored config auth: {e}", exc_info=True)

        return {
            "success": True,
            "connector": connector
        }
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"❌ Error getting connector instance: {str(e)}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load this connector")
        ) from e

@router.get("/api/v1/connectors/{connector_id}/config", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ)), Depends(keep_connector_inside_connection)])
async def get_connector_instance_config(
    connector_id: str,
    request: Request
) -> dict[str, Any]:
    """
    Get configuration for a specific connector instance.

    Returns both registry metadata and instance-specific configuration
    from etcd (excluding sensitive credentials).

    Args:
        connector_id: Unique instance key
        request: FastAPI request object

    Returns:
        Dictionary with connector configuration

    Raises:
        HTTPException: 404 if instance not found
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry

    try:
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        is_admin = is_request_admin(request)
        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )
        # Get instance from registry
        instance = await connector_registry.get_connector_instance(
            connector_id=connector_id,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin
        )
        if not instance:
            logger.info(f"Connector instance {connector_id} not found or access denied")
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )

        # The config carries the owner's credentials, so being able to see a personal
        # connector (as a share recipient can, where connectors are shared) is not enough to read it.
        if instance.get("scope") == ConnectorScope.PERSONAL.value and instance.get("createdBy") != user_id:
            logger.warning(f"Config read refused for personal connector {connector_id}: caller is not its creator")
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only the person who created this connector can view its configuration",
            )

        connector_type = instance.get("type", "")
        await check_beta_connector_access(connector_type, request)

        # Load configuration from etcd
        config_service = resolve_config_service(container, org_id)
        config_path = _get_config_path_for_instance(connector_id)

        # Only an absent value is an empty form. A value that is stored but cannot be read is a 503 (the panel shows the
        # banner and the explicit replacement), and so is a store that cannot be reached: neither is "not configured".
        config = await await_or_503(read_oauth_config(config_service, config_path))
        if not config:
            config = {"auth": {}, "sync": {}, "filters": {}}

        config = _config_for_response(
            config, await _secret_auth_field_names(connector_registry, connector_type)
        )
        config = show_unstated_mode(await connector_registry.get_connector_metadata(connector_type), config)

        # Clean auth section in config (remove redundant OAuth fields that aren't needed)
        if OAuthConfigKeys.AUTH in config:
            auth_config = config[OAuthConfigKeys.AUTH].copy()
            # Remove OAuth-specific fields that are fetched from OAuth config registry when needed
            # These are stored in etcd but not needed in the response
            auth_config.pop(AuthFieldKeys.AUTHORIZE_URL, None)
            auth_config.pop(AuthFieldKeys.TOKEN_URL, None)
            auth_config.pop("scopes", None)
            # oauthConfigs is not needed in config response (OAuth configs are fetched separately)
            auth_config.pop("oauthConfigs", None)
            config[OAuthConfigKeys.AUTH] = auth_config

        # Build response
        response_data = {
            "connector_id": connector_id,
            "name": instance.get("name"),
            "type": instance.get("type"),
            "appGroup": instance.get("appGroup"),
            "authType": instance.get("authType"),
            "scope": instance.get("scope"),
            "createdBy": instance.get("createdBy"),
            "updatedBy": instance.get("updatedBy"),
            "appDescription": instance.get("appDescription", ""),
            "appCategories": instance.get("appCategories", []),
            "supportsRealtime": instance.get("supportsRealtime", False),
            "supportsSync": instance.get("supportsSync", False),
            "supportsAgent": instance.get("supportsAgent", False),
            "iconPath": instance.get("iconPath", "/icons/connectors/default.svg"),
            "config": config,
            "isActive": instance.get("isActive", False),
            "isConfigured": instance.get("isConfigured", False),
            "isAuthenticated": instance.get("isAuthenticated", False),
            "createdAtTimestamp": instance.get("createdAtTimestamp"),
            "updatedAtTimestamp": instance.get("updatedAtTimestamp")
        }

        return {
            "success": True,
            "config": response_data
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting config for instance {connector_id}: {e}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load this connector's settings")
        ) from e


@router.post(
    "/api/v1/connectors/{connector_id}/sync/stop",
    dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_SYNC)), Depends(keep_connector_inside_connection)],
)
async def stop_connector_sync(
    connector_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict[str, Any]:
    """Request cancellation of the in-flight sync for a connector.

    Fire-and-forget: cancels the task without awaiting its unwind, because a
    task stuck in a blocking SDK call cannot be interrupted until it yields and
    would otherwise hang this request. The task writes IDLE itself when it
    actually stops.

    When nothing is running, this self-heals a stale SYNCING/FULL_SYNCING
    status or a stuck isLocked, so a crash never leaves the UI wedged until the
    next service restart.

    Deliberately not guarded by a not-locked dependency — stop must work during
    the full-sync lock window and against a stuck lock.
    """
    container = request.app.container
    logger = container.logger()

    instance = await get_validated_connector_instance(connector_id, request)

    # Before any branch below: a request queued behind this run would otherwise
    # be re-issued the moment it ends, by the finalizer or a later sweep, and
    # the connector the user just stopped would start again.
    # pendingFullSync is deliberately kept: a filter change sets it, and the
    # sync that applies a connector's new scope is owed until one runs. The cost
    # is that a stopped full-sync request runs as a full sync next time.
    async def record(*, keep_request: bool = False) -> None:
        try:
            await record_stop(graph_provider, connector_id, keep_request=keep_request)
        except Exception as e:
            logger.warning(
                f"Could not clear pending resync flags for {connector_id} "
                f"while stopping: {e}"
            )

    await record()

    # Recorded again after every signal: the run may have written its start since the
    # first time, and a start on the row before the signal carries no mark of the stop.
    # Only marked: a flag set since may be a request made after the stop.
    coordinator = get_coordinator()
    if coordinator is not None and coordinator.is_running_here(connector_id):
        await coordinator.request_stop(connector_id)
        await record(keep_request=True)
        return {
            "success": True,
            "stopped": True,
            "status": instance.get("status"),
            "message": "Stop requested. The sync will halt shortly.",
        }

    # Running on another process: record the stop and leave the graph alone.
    # Falling through to the repair block below would mark a live sync IDLE,
    # after which the start guard reads IDLE and lets a second one begin — a
    # second, independent route to duplicate records.
    dispatcher = get_dispatcher()
    if dispatcher is not None and await dispatcher.request_stop(connector_id):
        await record(keep_request=True)
        return {
            "success": True,
            "stopped": True,
            "status": instance.get("status"),
            "message": "Stop requested. The sync will halt shortly.",
        }

    # Nothing running: idempotent no-op, plus repair of stale stored state.
    try:
        app_doc = await graph_provider.get_document(
            connector_id, CollectionNames.APPS.value
        )
    except Exception as e:
        logger.error(f"Failed to read app doc for {connector_id} during stop: {e}")
        app_doc = None

    if app_doc and (
        app_doc.get("status")
        in (
            AppStatus.SYNCING.value,
            AppStatus.FULL_SYNCING.value,
            AppStatus.QUEUED.value,
        )
        or app_doc.get("isLocked")
    ):
        # Re-check: reading the doc yielded the loop, so a sync event may have
        # been consumed meanwhile — repairing now would mark a just-started
        # sync IDLE. Cancel it instead, as if it had been running all along.
        if coordinator is not None and coordinator.is_running_here(connector_id):
            await coordinator.request_stop(connector_id)
            await record(keep_request=True)
            return {
                "success": True,
                "stopped": True,
                "status": app_doc.get("status"),
                "message": "Stop requested. The sync will halt shortly.",
            }

        # Never repair on a guess. Two ways to be wrong here, and the boot sweep
        # already guards both (connectors_main.reset_stale_sync_state).
        #
        # First: no coordinator at all, or one that cannot answer for other
        # processes, in a deployment where other processes exist. Its view is
        # then a per-process dict. Repairing writes IDLE over a sync still
        # running elsewhere, and unlike the case below there is no claim left to
        # decline the follow-up, so a genuinely concurrent second sync can start.
        if connector_processes(max_connector_workers()) > 1 or sync_executor_enabled():
            if coordinator is None or not getattr(
                coordinator, "reports_liveness", False
            ):
                # The stop was sent above, to this worker only. A running sync moves its
                # heartbeat every minute, so a status with none for the stale window is left by a worker that died, and
                # is repaired while the document still shows that run. So is a run this pod's previous process started.
                now = get_epoch_timestamp_in_ms()
                left_here = run_left_by_this_pod(app_doc, workers=max_connector_workers(), sync_executor=sync_executor_enabled())
                # Not owing a resync: the person asked to stop, and the flag was cleared above.
                looks_dead = run_looks_dead(app_doc, now, logger, workers=max_connector_workers(), sync_executor=sync_executor_enabled())
                if (left_here or looks_dead) and await repair_stale_sync(
                    graph_provider, connector_id, app_doc, now, owe_resync=False,
                ):
                    logger.warning(
                        "Repaired a sync status left by a process that is gone", extra={"connector_id": connector_id, "left_by_this_pod": left_here},
                    )
                    return {
                        "success": True,
                        "stopped": False,
                        "status": AppStatus.IDLE.value,
                        "message": (
                            "The process running this sync had stopped; the sync was marked failed." if left_here
                            else "The sync had made no progress for a long time and was marked failed."
                        ),
                    }
                logger.info("Stop sent; the sync may be running in another worker", extra={"connector_id": connector_id})
                # Record the stop on that very run, so the later repair of it (start-up sweep or periodic check) leaves it
                # stopped instead of owing it a resync (repair_stale_sync). A run that started since is not touched.
                started = app_doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT)
                if (
                    started is not None
                    and app_doc.get("status") in (AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value)
                    and not stop_was_requested(app_doc)  # already marked by record_stop
                ):
                    try:
                        await graph_provider.update_node_fields_if_match(
                            connector_id, CollectionNames.APPS.value, {SYNC_STOP_REQUESTED_FOR: started},
                            {ConnectorStateKeys.LAST_SYNC_STARTED_AT: started, "status": app_doc.get("status")},
                        )
                    except Exception as e:
                        logger.warning(f"Could not record the stop on {connector_id}'s run: {e}")
                message = "Stop sent, but another worker may be running this sync, and this one cannot stop it there."
                # The periodic repair only picks up a running status: a queued or locked connector is not promised it.
                if app_doc.get("status") in (AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value):
                    message += (
                        " If no sync is running, the connector is marked failed automatically within "
                        f"{STALE_SYNC_REPAIR_INTERVAL_SEC // 60} minutes after it has shown no progress for "
                        f"{stale_sync_after_ms() // 60000} minutes."
                    )
                return {
                    "success": True,
                    "stopped": False,
                    "status": app_doc.get("status"),
                    "message": message,
                }

        # Second: a transient error inside request_stop returns False, which is
        # not the same as "nothing is running". Ask the coordinator directly.
        if coordinator is not None and getattr(coordinator, "reports_liveness", False):
            try:
                if connector_id in await coordinator.peek_many([connector_id]):
                    # The stop above was not recorded, so nothing will halt this
                    # sync unless a retry records it.
                    if dispatcher is not None and await dispatcher.request_stop(connector_id):
                        await record(keep_request=True)
                        return {
                            "success": True,
                            "stopped": True,
                            "status": app_doc.get("status"),
                            "message": "Stop requested. The sync will halt shortly.",
                        }
                    return {
                        "success": True,
                        "stopped": False,
                        "status": app_doc.get("status"),
                        "message": (
                            "A sync is running on another process, but the stop "
                            "could not be recorded. Try again shortly."
                        ),
                    }
            except Exception as e:
                logger.error(
                    f"Could not confirm whether {connector_id} is syncing "
                    f"elsewhere; leaving its status alone: {e}"
                )
                return {
                    "success": True,
                    "stopped": False,
                    "status": app_doc.get("status"),
                    "message": (
                        "Could not determine whether a sync is running. "
                        "Nothing was changed; try again shortly."
                    ),
                }

        # A doc mid-deletion is not stale sync state. Clearing its lock removes
        # the guard other routes use to refuse work while deletion runs.
        if app_doc.get("status") == "DELETING":
            return {
                "success": True,
                "stopped": False,
                "status": "DELETING",
                "message": "Connector is being deleted; nothing to stop.",
            }

        repair_status = AppStatus.IDLE.value
        repaired = await write_app_status(
            graph_provider, logger, connector_id, repair_status, is_locked=False,
            # A full sync that died this way never finished: its prep had already
            # removed the permission edges it was going to rebuild.
            full_sync_owed=app_doc.get("status") == AppStatus.FULL_SYNCING.value,
        )
        logger.warning(
            f"Repaired stale sync status for connector {connector_id} via stop request"
        )
        # Report what the connector is actually left in. Claiming IDLE after a
        # failed write, or for a doc deliberately kept DELETING, tells the
        # caller the connector is usable when it is still wedged.
        return {
            "success": True,
            "stopped": False,
            "status": repair_status if repaired else app_doc.get("status"),
            "message": (
                "No sync was running; stale status repaired."
                if repaired
                else "No sync is running, but the stored status could not be repaired."
            ),
        }

    return {
        "success": True,
        "stopped": False,
        "status": (app_doc or {}).get("status") or AppStatus.IDLE.value,
        "message": "No sync is currently running.",
    }


@router.put("/api/v1/connectors/{connector_id}/config/auth", dependencies=[Depends(require_interactive_session_except(_CONNECTOR_AUTH_UPDATE_ALLOWED)), Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE)), Depends(keep_connector_inside_connection), Depends(require_connector_not_locked)])
async def update_connector_instance_auth_config(
    connector_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict[str, Any]:
    """
    Update authentication configuration for a connector instance.

    Request body must contain:
    - auth: Authentication configuration
    - base_url: Optional base URL for OAuth redirects

    Args:
        connector_id: Unique instance key
        request: FastAPI request object

    Returns:
        Dictionary with updated configuration

    Raises:
        HTTPException: 400 for invalid data, 404 if instance not found
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry
    saved_app = _SavedApp()
    config_saved = False

    try:
        # Use dependency to validate and retrieve connector instance
        instance = await get_validated_connector_instance(connector_id, request)

        # Extract user info for later use
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        is_admin = is_request_admin(request)
        connector_type = instance.get("type", "")

        body = await read_json_object(request)
        base_url = body.get("baseUrl", "")

        if "auth" not in body:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Auth configuration is required"
            )
        _require_auth_is_object(body["auth"])

        # Trim whitespace from config values before processing
        body = _trim_connector_config(body)

        # Additional validation: Connector must be disabled for auth config updates
        if instance.get("isActive"):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Cannot update authentication configuration while connector is active. Please disable the connector first."
            )

        config_service = resolve_config_service(container, org_id)
        config_path = _get_config_path_for_instance(connector_id)

        # Get existing config to merge with new values (an unreadable one is replaced only by an explicit replacement)
        existing_config, replacing = await _read_for_save(config_service, config_path, raise_on_error=True)
        if not existing_config:
            existing_config = {}

        # Merge new auth configuration with existing config
        # Filter out OAuth credential fields - only store reference ID
        # A deep copy: the config service hands out its cached object, and a save that is
        # refused below must leave it as it was.
        new_config = copy.deepcopy(existing_config) if existing_config else {}
        secret_auth_fields = await _secret_auth_field_names(connector_registry, connector_type)
        auth_config_raw = _without_masked_secrets(
            _without_server_set_auth_fields(body.get(OAuthConfigKeys.AUTH, {})), secret_auth_fields
        )
        _reject_auth_the_connector_refuses(
            connector_type, auth_config_raw, _auth_section(cast(object, existing_config)), instance.get("authType"),
            scope=instance.get("scope"),
        )
        _refuse_kept_secret_for_new_address(
            auth_config_raw, _auth_section(cast(object, existing_config)), secret_auth_fields,
            await _auth_schema_fields(connector_registry, connector_type),
        )

        # Auto-create or update OAuth config if OAuth fields are provided and user is admin
        # This happens when admin updates connector auth with OAuth credentials directly
        auth_type = instance.get("authType", "").upper()
        oauth_app_id = auth_config_raw.get("oauthConfigId")

        # Only OAUTH links an OAuth app, not OAUTH_ADMIN_CONSENT. A member changes only their own
        # personal connector (get_validated_connector_instance), where client credentials become
        # their own OAuth app; an admin's on a team connector become the org's.
        if auth_type == AuthType.OAUTH and _has_oauth_credentials(auth_config_raw, connector_type):
            saved_app.named_app_id = oauth_app_id
            saved = await _handle_oauth_config_creation(
                connector_type=connector_type,
                auth_config=auth_config_raw,
                instance_name=instance.get("name", f"{connector_type} Connector"),
                user_id=user_id,
                org_id=org_id,
                is_admin=is_admin,
                config_service=config_service,
                oauth_config_id=None,
                auth_type=auth_type,
                base_url=base_url,
                logger=logger,
                connector_scope=instance.get("scope"),
                attempted_app_ids=saved_app.attempted_app_ids,
            )
            if saved.written and saved.app_id != saved_app.named_app_id:
                saved_app.created_app_id = saved.app_id
            if saved.app_id:
                oauth_app_id = saved.app_id
                logger.info(f"Saved the OAuth app for connector {connector_id}")

        # Merge auth config with existing to preserve important fields like connectorScope
        existing_auth_config = existing_config.get(OAuthConfigKeys.AUTH, {}) or {}

        # Filter out OAuth credential fields from auth config - only for OAUTH type
        # For other auth types (OAUTH_ADMIN_CONSENT, API_TOKEN, etc.), keep all fields
        # as they may be needed for those authentication methods
        auth_config_clean = {}

        if auth_type == AuthType.OAUTH:
            # Strip only OAuth fields marked ``is_secret=True`` (e.g. ``clientSecret``).
            # Non-secret OAuth fields (``instanceUrl``, ``clientId``, provider URLs)
            # must stay on the instance config — runtime code (token refresh, API
            # clients for self-managed connectors like GitLab EE / ServiceNow) reads
            # them from here.
            secret_oauth_field_names = _get_secret_oauth_field_names_from_registry(connector_type)
            auth_config_clean = {
                key: value
                for key, value in auth_config_raw.items()
                if key not in secret_oauth_field_names
            }

            # Ensure OAuth app ID is set if it was created/updated
            if oauth_app_id:
                auth_config_clean["oauthConfigId"] = oauth_app_id
        else:
            # For non-OAUTH auth types, keep all fields as they may be needed
            # (e.g., clientId/clientSecret for OAUTH_ADMIN_CONSENT, API_TOKEN, etc.)
            auth_config_clean = auth_config_raw.copy()

        # Merge with existing auth config to preserve fields like connectorScope
        # Start with existing config, then overlay with new values
        merged_auth_config = existing_auth_config.copy()
        merged_auth_config.update(auth_config_clean)
        # The auth type is fixed once a connector exists. A body's own authType would pick
        # another client (Jira Cloud's BASIC_AUTH skips the Atlassian-site check).
        if auth_type:
            merged_auth_config["authType"] = auth_type

        _require_valid_auth_config(connector_type, merged_auth_config, scope=instance.get("scope"))
        new_config[OAuthConfigKeys.AUTH] = merged_auth_config
        if connector_type:
            merged_auth_config["connectorType"] = connector_type

        shared_oauth_config = None
        linked_oauth_app_id = merged_auth_config.get(OAuthConfigKeys.OAUTH_CONFIG_ID) if auth_type == AuthType.OAUTH else None
        if linked_oauth_app_id:
            shared_oauth_config = await _link_to_shared_oauth_app(
                merged_auth_config,
                connector_type,
                org_id,
                named_in_request=bool(oauth_app_id),
                container=container,
                config_service=config_service,
                logger=logger,
                user_id=user_id,
                connector_scope=instance.get("scope"),
            )

        # Clear credentials and OAuth state when auth config is updated
        new_config[OAuthConfigKeys.CREDENTIALS] = None
        new_config["oauth"] = None

        # Add OAuth metadata from registry if applicable
        # Only OAUTH type supports OAuth configs, not OAUTH_ADMIN_CONSENT
        auth_type = instance.get("authType", "").upper()
        if auth_type == AuthType.OAUTH:
            metadata = await connector_registry.get_connector_metadata(connector_type)
            auth_metadata = metadata.get(OAuthConfigKeys.CONFIG, {}).get(OAuthConfigKeys.AUTH, {})


            # Get OAuth config from oauthConfigs (same as _prepare_connector_config)
            oauth_configs = auth_metadata.get("oauthConfigs", {})
            oauth_config = oauth_configs.get(auth_type, {}) if oauth_configs else {}

            # Get redirect URI from auth schema (same as _prepare_connector_config)
            auth_schemas = auth_metadata.get("schemas", {})
            selected_auth_schema = auth_schemas.get(auth_type, {}) if auth_schemas else {}
            redirect_uri = selected_auth_schema.get(AuthFieldKeys.REDIRECT_URI, "")
            if redirect_uri:
                oauth_base_url = await resolve_oauth_base_url(config_service, base_url)
                redirect_uri = f"{oauth_base_url}/{redirect_uri}"

            # Only use registry defaults if user hasn't provided these values
            oauth_updates = {
                "scopes": oauth_config.get("scopes", []),
                AuthFieldKeys.REDIRECT_URI: redirect_uri,
                "authType": auth_type,
            }

            if linked_oauth_app_id:
                # Same rule as create and the full-config save: the app's URLs, else the registry's.
                shared_urls = shared_oauth_config or {}
                oauth_updates[AuthFieldKeys.AUTHORIZE_URL] = shared_urls.get(AuthFieldKeys.AUTHORIZE_URL) or oauth_config.get(AuthFieldKeys.AUTHORIZE_URL, "")
                oauth_updates[AuthFieldKeys.TOKEN_URL] = shared_urls.get(AuthFieldKeys.TOKEN_URL) or oauth_config.get(AuthFieldKeys.TOKEN_URL, "")
            else:
                # Preserve user-provided authorizeUrl and tokenUrl if they exist
                if not new_config[OAuthConfigKeys.AUTH].get(AuthFieldKeys.AUTHORIZE_URL):
                    oauth_updates[AuthFieldKeys.AUTHORIZE_URL] = oauth_config.get(AuthFieldKeys.AUTHORIZE_URL, "")
                if not new_config[OAuthConfigKeys.AUTH].get(AuthFieldKeys.TOKEN_URL):
                    oauth_updates[AuthFieldKeys.TOKEN_URL] = oauth_config.get(AuthFieldKeys.TOKEN_URL, "")
            new_config[OAuthConfigKeys.AUTH].update(oauth_updates)

        # Always the connector's own scope, never a stored or sent one: the runtime reads it to
        # hold a person's own connector to public addresses.
        connector_scope = instance.get("scope")
        if not connector_scope:
            connector_doc = await graph_provider.get_document(connector_id, CollectionNames.APPS.value)
            connector_scope = (connector_doc or {}).get("scope", "")
        new_config[OAuthConfigKeys.AUTH]["connectorScope"] = connector_scope

        if replacing:
            _require_secrets_entered_again(
                new_config.get(OAuthConfigKeys.AUTH), await _required_secret_auth_fields(connector_registry, connector_type, auth_type)
            )
            # The stored mode cannot be read: the replacement starts as a new connector does.
            new_connector_mode(await connector_registry.get_connector_metadata(connector_type), new_config)

        # Save configuration
        if not await _save_if_unchanged(config_service, config_path, existing_config, new_config):
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail=action_failed("save this connector's sign-in details"),
            )
        config_saved = True
        await forget_workspace_name(config_service, connector_id)
        logger.info(f"Updated auth config for instance {connector_id}")
        await _store_config_action_items(request, connector_type, connector_id, _auth_section(cast(object, new_config)), logger)

        # Cleanup existing connector instance if it exists (auth config changed)
        # User will need to toggle/enable again to re-initialize with new auth config
        note_sign_in_change(connector_id)
        await evict_cached_connector(container, connector_id, logger)

        # Update instance status - mark as configured but not authenticated
        # Connector will be initialized and authenticated when user clicks Enable
        updates = {
            ConnectorStateKeys.IS_CONFIGURED: True,
            ConnectorStateKeys.IS_AUTHENTICATED: False,  # Will be set to True after successful toggle/enable
            ConnectorStateKeys.IS_ACTIVE: False,  # Disable if auth config changed - user must re-enable
            ConnectorStateKeys.UPDATED_AT_TIMESTAMP: get_epoch_timestamp_in_ms(),
            ConnectorStateKeys.UPDATED_BY: user_id,
            ConnectorStateKeys.AUTHENTICATED_BY: user_id,
        }
        updated_instance = await connector_registry.update_connector_instance(
            connector_id=connector_id,
            updates=updates,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin,
            raise_on_error=True,
        )
        if not updated_instance:
            # Gone or no longer the caller's since the read above: a store failure raises instead.
            logger.info("connector.update.not_found connector_id=%s op=auth_config", connector_id)
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )

        return {
            "success": True,
            "config": _config_for_response(new_config, secret_auth_fields),
            "message": "Authentication configuration saved successfully."
        }

    except HTTPException as e:
        explained = e if config_saved else saved_app.explain(e)
        if explained is e:
            raise
        raise explained from e
    except Exception as e:
        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="auth_config", connector_id=connector_id)
        error = HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("save this connector's sign-in details")
        )
        raise (error if config_saved else saved_app.explain(error)) from e


@router.put("/api/v1/connectors/{connector_id}/config/filters-sync", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE)), Depends(keep_connector_inside_connection), Depends(require_connector_not_locked)])
async def update_connector_instance_filters_sync_config(
    connector_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict[str, Any]:
    """
    Update filters and sync configuration for a connector instance.

    Request body can contain:
    - sync: Sync settings
    - filters: Filter configuration

    Validation:
    - Connector must be disabled (isActive = false)
    - For OAUTH connectors, isAuthenticated must be true

    Args:
        connector_id: Unique instance key
        request: FastAPI request object

    Returns:
        Dictionary with updated configuration

    Raises:
        HTTPException: 400 for invalid data, 404 if instance not found
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry

    try:
        # Use dependency to validate and retrieve connector instance
        instance = await get_validated_connector_instance(connector_id, request)

        # Extract user info for later use
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        is_admin = is_request_admin(request)

        body = await read_json_object(request)
        if body.get("sync"):
            _refuse_sync_of_a_push_source(instance)

        if "sync" not in body and "filters" not in body:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Sync or filters configuration is required"
            )

        # Trim whitespace from config values before processing
        body = _trim_connector_config(body)
        _require_filter_sections_are_objects(body.get("filters"), instance.get("type"))
        _normalize_filter_sections(body.get("filters"))

        # Validation: Connector must be disabled
        if instance.get("isActive"):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Cannot update filters and sync configuration while connector is active. Please disable the connector first."
            )

        config_service = resolve_config_service(container, org_id)
        config_path = _get_config_path_for_instance(connector_id)

        # Get existing config to merge with new values
        existing_config = await read_oauth_config(config_service, config_path)

        # Merge new configuration with existing config
        # Only update sections that are provided in the request
        # A deep copy: the config service hands out its cached object, and a save that is
        # refused below must leave it as it was.
        new_config = copy.deepcopy(existing_config) if existing_config else {}

        stored_sync_values = _saved_sync_values(existing_config)

        # Update sync section if provided
        if "sync" in body and isinstance(body["sync"], dict):
            if "sync" in new_config and isinstance(new_config["sync"], dict):
                new_config["sync"] = {**new_config["sync"], **body["sync"]}
            else:
                new_config["sync"] = body["sync"]

        # Update filters section if provided
        if "filters" in body and isinstance(body["filters"], dict):
            # Initialize filters section if it doesn't exist
            if "filters" not in new_config:
                new_config["filters"] = {}

            # Merge filters section: preserve sync and indexing separately
            for key in ["sync", "indexing"]:
                if key in body["filters"]:
                    new_config["filters"][key] = body["filters"][key]

        keep_access_mode(existing_config, new_config, body)
        await _validate_sync_custom_fields(connector_registry, instance.get("type", ""), body.get("sync"), new_config)
        _settle_filter_rows(new_config, existing_config, instance.get("type"))
        if isinstance((body.get("filters") or {}).get("sync"), dict):
            await _validate_sync_filter_selections(
                connector_registry, instance.get("type", ""), new_config, "saving",
                stored_sync_values=stored_sync_values, new_folder_rules=True,
            )
        await _canonicalise_code_entries(
            container=container, connector_id=connector_id, instance=instance, connector_registry=connector_registry,
            graph_provider=graph_provider, user_id=user_id, org_id=org_id, is_admin=is_admin, new_config=new_config, stored_sync_values=stored_sync_values, logger=logger,
        )

        # Sync points and edges are deleted only when the filters change what is indexed (one rule for every
        # route that saves filters).
        old_filters = (existing_config or {}).get("filters") or {}
        new_filters = new_config.get("filters") or {}
        old_sync_filters, new_sync_filters = old_filters.get("sync") or {}, new_filters.get("sync") or {}
        first_time_sync_filters = not old_sync_filters and bool(new_sync_filters)
        sync_filters_changed = sync_filters_changed_beyond_branch(old_sync_filters, new_sync_filters)
        # An indexing change applies to records already synced only when they are synced again.
        indexing_changed = indexing_filters_changed(old_filters.get("indexing"), new_filters.get("indexing"))
        needs_full_resync = code_filters_need_full_sync(existing_config, new_config) or indexing_changed
        secret_auth_fields = await _secret_auth_field_names(connector_registry, instance.get("type", ""))
        if needs_full_resync:
            await _owe_full_sync(
                connector_registry, connector_id, user_id, org_id, is_admin, logger, indexing_changed=indexing_changed,
            )
        # Save configuration
        saved = await _save_if_unchanged(config_service, config_path, existing_config, new_config)
        logger.info(f"Updated filters-sync config for instance {connector_id}")
        if saved and opened_to_workspace(existing_config, new_config):
            await tell_of_workspace_access(container, instance, connector_id=connector_id, actor_id=user_id, org_id=org_id)

        if needs_full_resync:
            logger.info(f"Sync filters changed for connector {connector_id}; marking pendingFullSync")
        else:
            logger.info(f"No sync filter change for connector {connector_id}")

        # For filters/sync updates, keep connector status as is
        # Only update the timestamp
        updates = {
            "isConfigured": True,
            "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
            "updatedBy": user_id
        }
        if needs_full_resync:
            updates[ConnectorStateKeys.PENDING_FULL_SYNC] = True  # Again, after the save: see _owe_full_sync.

        # The next full sync may delete what the new scope leaves out, past the usual share, and de-index what an
        # indexing filter now leaves out.
        if sync_filters_changed and not first_time_sync_filters:
            updates[ConnectorStateKeys.SCOPE_CHANGED_AT] = updates["updatedAtTimestamp"]
        if indexing_changed:
            updates[ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT] = updates["updatedAtTimestamp"]
        updated_instance = await connector_registry.update_connector_instance(
            connector_id=connector_id,
            updates=updates,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin,
            raise_on_error=True,
        )
        if not updated_instance:
            # Gone or no longer the caller's since the read above: a store failure raises instead.
            logger.info("connector.update.not_found connector_id=%s op=filters_sync", connector_id)
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )

        return {
            "success": True,
            "config": _config_for_response(new_config, secret_auth_fields),
            "message": "Filters and sync configuration saved successfully.",
            "syncFiltersChanged": needs_full_resync,
        }

    except HTTPException:
        raise
    except Exception as e:
        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="filters_sync", connector_id=connector_id)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("save what this connector syncs")
        ) from e


@router.put("/api/v1/connectors/{connector_id}/config", dependencies=[Depends(require_interactive_session_except(_CONNECTOR_UPDATE_ALLOWED)), Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE)), Depends(keep_connector_inside_connection), Depends(require_connector_not_locked)])
async def update_connector_instance_config(
    connector_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> dict[str, Any]:
    """
    Update configuration for a connector instance.

    Request body can contain:
    - auth: Authentication configuration. When an admin sends OAuth client credentials
      for an OAUTH connector not yet linked to an OAuth app, an app is created from them
      and linked (``auth.oauthConfigId``), as the create and auth-only saves do.
    - sync: Sync settings
    - filters: Filter configuration
    - base_url: Optional base URL for OAuth redirects

    Args:
        connector_id: Unique instance key
        request: FastAPI request object

    Returns:
        Dictionary with updated configuration

    Raises:
        HTTPException: 400 for invalid data, 404 if instance not found
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry
    saved_app = _SavedApp()
    config_saved = False
    signs_out = False

    try:
        # Use dependency to validate and retrieve connector instance
        instance = await get_validated_connector_instance(connector_id, request)

        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        is_admin = is_request_admin(request)
        connector_type = instance.get("type", "")

        body = await read_json_object(request)
        if body.get("sync"):
            _refuse_sync_of_a_push_source(instance)
        base_url = body.get("baseUrl", "")
        oauth_config_id = body.get("oauthConfigId")  # Reference to stored OAuth config

        # Trim whitespace from config values before processing
        body = _trim_connector_config(body)
        _require_filter_sections_are_objects(body.get("filters"), connector_type)
        _normalize_filter_sections(body.get("filters"))
        if "auth" in body:
            _require_auth_is_object(body["auth"])
        secret_auth_fields = await _secret_auth_field_names(connector_registry, connector_type)
        if isinstance(body.get("auth"), dict):
            body["auth"] = _without_masked_secrets(
                _without_server_set_auth_fields(body["auth"]), secret_auth_fields
            )

        # Prevent saving configuration when connector is active
        # Only allow filter/sync updates when connector is active (these don't require re-initialization)
        if instance.get("isActive"):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Cannot update configuration while connector is active. Please disable the connector first."
            )

        config_service = resolve_config_service(container, org_id)
        config_path = _get_config_path_for_instance(connector_id)

        # Get existing config to merge with new values (an unreadable one is replaced only by an explicit replacement)
        existing_config, replacing = await _read_for_save(config_service, config_path, raise_on_error=True)
        if not existing_config:
            existing_config = {}
        # The values saved before this request, for the folder checks below.
        stored_sync_values = _saved_sync_values(existing_config)

        # Merge new configuration with existing config
        # Only update sections that are provided in the request
        # A deep copy: the config service hands out its cached object, and a save that is
        # refused below must leave it as it was.
        new_config = copy.deepcopy(existing_config) if existing_config else {}

        # Determine which sections are being updated
        auth_updated = "auth" in body

        # Whether the credentials actually changed, which is a different question
        # from whether the body carried an "auth" section. ``auth_updated`` above
        # still drives normalisation (OAuth config resolution, redirect URIs),
        # which must run whenever auth is present. Tearing the connector down and
        # clearing isActive must not: a client that round-trips the whole config
        # to edit a sync setting would otherwise de-authenticate a working
        # connector on every save.
        _incoming_auth = body.get("auth")
        _stored_auth = (existing_config or {}).get("auth") or {}
        if isinstance(_incoming_auth, dict):
            _refuse_kept_secret_for_new_address(
                _incoming_auth, _stored_auth, secret_auth_fields, await _auth_schema_fields(connector_registry, connector_type)
            )
        # A linked connector keeps no copy of its app's secrets, so a secret sent back in
        # full has nothing here to differ from; one that changes the app is caught when
        # the app is written below. A secret still stored on the connector does count.
        _secrets_kept_on_app = (
            {
                spelling
                for name in _get_secret_oauth_field_names_from_registry(connector_type)
                for spelling in (name, name.replace("Secret", "_secret"))
                if spelling not in _stored_auth
            }
            if _stored_auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
            else set()
        )
        auth_credentials_changed = isinstance(_incoming_auth, dict) and (
            any(
                _stored_auth.get(k) != v
                for k, v in _incoming_auth.items()
                if k not in _secrets_kept_on_app
            )
            or bool(oauth_config_id and oauth_config_id != _stored_auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID))
        )

        for section in ["auth", "sync", "filters"]:
            if section in body and isinstance(body[section], dict):
                # For filters section, we need special handling to preserve sync/indexing separately
                if section == "filters":
                    # Initialize filters section if it doesn't exist
                    if section not in new_config:
                        new_config[section] = {}

                    # Merge filters section: preserve sync and indexing separately
                    # If body has filters.sync, update only filters.sync (preserve filters.indexing)
                    # If body has filters.indexing, update only filters.indexing (preserve filters.sync)
                    for key in ["sync", "indexing"]:
                        if key in body[section]:
                            # Replace the entire sync or indexing subsection
                            new_config[section][key] = body[section][key]
                elif section in new_config and isinstance(new_config[section], dict):
                    # For auth and sync sections, merge at top level (preserve existing values)
                    new_config[section] = {**new_config[section], **body[section]}
                else:
                    # Section doesn't exist, add it
                    new_config[section] = body[section]

        if auth_updated:
            _reject_auth_the_connector_refuses(
                connector_type, _auth_section(cast(object, body)), _auth_section(cast(object, existing_config)),
                instance.get("authType"), scope=instance.get("scope"),
            )
        keep_access_mode(existing_config, new_config, body)
        replaced_mode = None
        if replacing:
            # The stored mode cannot be read: the replacement starts as a new connector does.
            replaced_mode = new_connector_mode(await connector_registry.get_connector_metadata(connector_type), new_config)
        await _validate_sync_custom_fields(connector_registry, instance.get("type", ""), body.get("sync"), new_config)
        _settle_filter_rows(new_config, existing_config, instance.get("type"))
        if isinstance((body.get("filters") or {}).get("sync"), dict):
            await _validate_sync_filter_selections(
                connector_registry, instance.get("type", ""), new_config, "saving",
                stored_sync_values=stored_sync_values, new_folder_rules=True,
            )
        await _canonicalise_code_entries(
            container=container, connector_id=connector_id, instance=instance, connector_registry=connector_registry,
            graph_provider=graph_provider, user_id=user_id, org_id=org_id, is_admin=is_admin, new_config=new_config, stored_sync_values=stored_sync_values, logger=logger,
        )

        if auth_updated and isinstance(new_config.get(OAuthConfigKeys.AUTH), dict):
            _require_valid_auth_config(connector_type, new_config[OAuthConfigKeys.AUTH], scope=instance.get("scope"))
        if auth_updated and connector_type and isinstance(new_config.get(OAuthConfigKeys.AUTH), dict):
            new_config[OAuthConfigKeys.AUTH]["connectorType"] = connector_type
        if auth_updated and instance.get("scope") and isinstance(new_config.get(OAuthConfigKeys.AUTH), dict):
            new_config[OAuthConfigKeys.AUTH]["connectorScope"] = instance["scope"]


        # Prevent auth type changes after connector creation
        # Check both body.auth.authType and body.authType (for backward compatibility)
        if auth_updated:
            new_auth_type = None
            if OAuthConfigKeys.AUTH in body and ConnectorRequestKeys.AUTH_TYPE in body.get(OAuthConfigKeys.AUTH, {}):
                new_auth_type = text_field(body[OAuthConfigKeys.AUTH], ConnectorRequestKeys.AUTH_TYPE).upper()
            elif ConnectorRequestKeys.AUTH_TYPE in body:
                new_auth_type = text_field(body, ConnectorRequestKeys.AUTH_TYPE).upper()

            # A sent authType that is null or empty is a change too, so it can't clear the stored one.
            if new_auth_type is not None:
                existing_auth_type = instance.get("authType", "").upper()
                if new_auth_type != existing_auth_type:
                    raise HTTPException(
                        status_code=HttpStatusCode.BAD_REQUEST.value,
                        detail=f"Cannot change auth type from '{existing_auth_type}' to '{new_auth_type}'. Auth type is locked after connector creation."
                    )

        # Add OAuth metadata from registry if applicable (only if auth is being updated)
        if auth_updated:
            # Use existing auth type from instance (cannot be changed)
            auth_type = instance.get("authType", "").upper()
            if auth_type in [AuthType.OAUTH, AuthType.OAUTH_ADMIN_CONSENT]:
                # An OAUTH connector reads its client ID and secret from its linked app, so
                # without one it can sign in but never start. An admin's client credentials
                # therefore go into an OAuth app, as on creating the connector and on the
                # auth-only save: a new app is created and linked once every required field
                # is there, and changed credentials update the app only when the request
                # names it (see _full_save_oauth_app).
                linked_inline_credentials = False
                if (
                    (is_admin or _is_personal_scope(instance.get("scope")))
                    and auth_type == AuthType.OAUTH
                    and not oauth_config_id
                    and isinstance(_incoming_auth, dict)
                    and isinstance(new_config.get(OAuthConfigKeys.AUTH), dict)
                ):
                    saved_app.named_app_id = _incoming_auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
                    oauth_app = await _full_save_oauth_app(
                        incoming_auth=_incoming_auth,
                        stored_auth=_stored_auth,
                        connector_type=connector_type,
                        instance=instance,
                        user_id=user_id,
                        org_id=org_id,
                        is_admin=is_admin,
                        config_service=config_service,
                        container=container,
                        base_url=base_url,
                        logger=logger,
                        attempted_app_ids=saved_app.attempted_app_ids,
                    )
                    if oauth_app:
                        oauth_app_id = oauth_app.app_id
                        if oauth_app.created:
                            saved_app.created_app_id = oauth_app_id
                        new_config[OAuthConfigKeys.AUTH][OAuthConfigKeys.OAUTH_CONFIG_ID] = oauth_app_id
                        if oauth_app.client_changed:
                            # Tokens issued to the old client no longer apply.
                            auth_credentials_changed = True
                        linked_inline_credentials = True
                        logger.info(f"Linked connector {connector_id} to OAuth app {oauth_app_id}")

                # If oauth_config_id is provided, fetch and merge OAuth config from etcd
                shared_oauth_config = None
                if oauth_config_id:
                    try:
                        shared_oauth_config = await _resolve_linkable_oauth_app(
                            container, connector_type, org_id, oauth_config_id, config_service,
                            user_id=user_id, connector_scope=instance.get("scope"),
                        )

                        if not shared_oauth_config:
                            logger.info(f"OAuth config {oauth_config_id} not found or access denied")
                            raise HTTPException(
                                status_code=HttpStatusCode.NOT_FOUND.value,
                                detail=f"OAuth config {oauth_config_id} not found or access denied"
                            )

                        # Store only the reference to OAuth config, not the sensitive fields
                        if OAuthConfigKeys.AUTH not in new_config:
                            new_config[OAuthConfigKeys.AUTH] = {}
                        new_config[OAuthConfigKeys.AUTH]["oauthConfigId"] = oauth_config_id
                        new_config[OAuthConfigKeys.AUTH]["oauthInstanceName"] = shared_oauth_config.get("oauthInstanceName")

                        annotate_oauth_inheritance(new_config[OAuthConfigKeys.AUTH], shared_oauth_config, org_id)
                        logger.info(f"Referenced OAuth config {oauth_config_id} for connector auth config")

                    except HTTPException:
                        raise
                    except Exception as e:
                        logger.error(f"Error fetching OAuth config {oauth_config_id}: {e}")
                        raise HTTPException(
                            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                            detail=action_failed("save this connector's settings")
                        ) from e
                elif auth_type == AuthType.OAUTH and isinstance(new_config.get(OAuthConfigKeys.AUTH), dict):
                    # No app named at the top level: a link inside ``auth``, sent now or saved
                    # earlier, still decides this connector's OAuth fields.
                    shared_oauth_config = await _link_to_shared_oauth_app(
                        new_config[OAuthConfigKeys.AUTH],
                        connector_type,
                        org_id,
                        named_in_request=linked_inline_credentials or (
                            isinstance(_incoming_auth, dict) and bool(_incoming_auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID))
                        ),
                        container=container,
                        config_service=config_service,
                        logger=logger,
                        user_id=user_id,
                        connector_scope=instance.get("scope"),
                    )

                metadata = await connector_registry.get_connector_metadata(connector_type)
                auth_metadata = metadata.get(ConnectorRequestKeys.CONFIG, {}).get(OAuthConfigKeys.AUTH, {})
                registry_oauth_config = (auth_metadata.get("oauthConfigs") or {}).get(auth_type, {})

                if OAuthConfigKeys.AUTH not in new_config:
                    new_config[OAuthConfigKeys.AUTH] = {}

                # Only authorizeUrl and tokenUrl: use etcd when present, else registry. A
                # connector with no app keeps URLs already saved on it (a ServiceNow
                # instance's own endpoints), as the auth-only save does.
                saved_auth = new_config.get(OAuthConfigKeys.AUTH) or {}
                if shared_oauth_config:
                    # The app's own values first, as sign-in and token refresh read them.
                    app_config = shared_oauth_config.get(OAuthConfigKeys.CONFIG) or {}
                    authorize_url = (
                        app_config.get(AuthFieldKeys.AUTHORIZE_URL)
                        or shared_oauth_config.get(AuthFieldKeys.AUTHORIZE_URL, "")
                        or registry_oauth_config.get(AuthFieldKeys.AUTHORIZE_URL, "")
                    )
                    token_url = (
                        app_config.get(AuthFieldKeys.TOKEN_URL)
                        or shared_oauth_config.get(AuthFieldKeys.TOKEN_URL, "")
                        or registry_oauth_config.get(AuthFieldKeys.TOKEN_URL, "")
                    )
                elif auth_type == AuthType.OAUTH and not saved_auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID):
                    authorize_url = saved_auth.get(AuthFieldKeys.AUTHORIZE_URL) or registry_oauth_config.get(AuthFieldKeys.AUTHORIZE_URL, "")
                    token_url = saved_auth.get(AuthFieldKeys.TOKEN_URL) or registry_oauth_config.get(AuthFieldKeys.TOKEN_URL, "")
                else:
                    authorize_url = registry_oauth_config.get(AuthFieldKeys.AUTHORIZE_URL, "")
                    token_url = registry_oauth_config.get(AuthFieldKeys.TOKEN_URL, "")
                # A placeholder host (ServiceNow's registry default) is never stored: with no
                # app, sign-in sends the connector's client secret to the token URL saved here.
                placeholders = _placeholder_oauth_urls(connector_type)
                if placeholders.get(AuthFieldKeys.AUTHORIZE_URL) == authorize_url:
                    authorize_url = ""
                if placeholders.get(AuthFieldKeys.TOKEN_URL) == token_url:
                    token_url = ""

                scopes = _apply_confluence_optional_jira_scope(
                    connector_type,
                    new_config.get(OAuthConfigKeys.AUTH, {}),
                    list(registry_oauth_config.get("scopes", [])),
                )

                auth_schemas = auth_metadata.get("schemas", {})
                selected_auth_schema = auth_schemas.get(auth_type, {}) if auth_schemas else {}
                redirect_uri = selected_auth_schema.get(AuthFieldKeys.REDIRECT_URI, "")
                if redirect_uri:
                    oauth_base_url = await resolve_oauth_base_url(config_service, base_url)
                    redirect_uri = f"{oauth_base_url}/{redirect_uri}"

                new_config[OAuthConfigKeys.AUTH].update({
                    AuthFieldKeys.AUTHORIZE_URL: authorize_url,
                    AuthFieldKeys.TOKEN_URL: token_url,
                    OAuthConfigKeys.SCOPES: scopes,
                    AuthFieldKeys.REDIRECT_URI: redirect_uri,
                    "authType": auth_type,
                })

                if shared_oauth_config:
                    _mirror_shared_instance_url(new_config[OAuthConfigKeys.AUTH], shared_oauth_config)

                linked_auth = new_config[OAuthConfigKeys.AUTH]
                secret_oauth_fields = _get_secret_oauth_field_names_from_registry(connector_type)
                if auth_type == AuthType.OAUTH and shared_oauth_config:
                    # The rest of the app's own values (its client ID) replace any older copy
                    # here, so the connector shows the client it signs in with.
                    _mirror_shared_client_fields(
                        linked_auth, shared_oauth_config, connector_type, secret_oauth_fields
                    )
                if auth_type == AuthType.OAUTH and linked_auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID):
                    # A linked connector keeps no copy of its app's secrets, as on the other
                    # saves: the app holds them, and a stale copy here would win in readers
                    # that prefer inline values (GoogleClient.get_individual_token).
                    for secret_field in secret_oauth_fields:
                        linked_auth.pop(secret_field, None)
                        linked_auth.pop(secret_field.replace("Secret", "_secret"), None)
                elif auth_type == AuthType.OAUTH and isinstance(_incoming_auth, dict):
                    # With no app, sign-in sends this connector's secret to its own token URL.
                    # A secret sent before that URL is the provider's own is refused, and
                    # nothing is stored.
                    sends_secret = any(
                        _oauth_field_value(_incoming_auth, name) is not None for name in secret_oauth_fields
                    )
                    missing_urls = [
                        name for name in placeholders if not linked_auth.get(name)
                    ]
                    if sends_secret and missing_urls:
                        raise HTTPException(
                            status_code=HttpStatusCode.BAD_REQUEST.value,
                            detail=(
                                "Send this connector's own authorize and token URLs "
                                "together with its client secret."
                            ),
                        )

        # Tokens go only with the credentials that issued them: sending ``auth`` back
        # unchanged (secrets as the mask) keeps the connector signed in.
        if auth_credentials_changed:
            new_config[OAuthConfigKeys.CREDENTIALS] = None
            new_config["oauth"] = None

        if replacing:
            _require_secrets_entered_again(
                new_config.get(OAuthConfigKeys.AUTH),
                await _required_secret_auth_fields(connector_registry, connector_type, instance.get("authType", "")),
            )

        # This route saves filters too: the same rule as the filters route decides whether the next sync is a full one.
        saves_filters = isinstance(body.get("filters"), dict)
        # An indexing change applies to records already synced only when they are synced again, as on the filters route.
        indexing_changed = saves_filters and indexing_filters_changed(
            ((existing_config or {}).get("filters") or {}).get("indexing"), (new_config.get("filters") or {}).get("indexing")
        )
        full_sync_owed = saves_filters and (code_filters_need_full_sync(existing_config, new_config) or indexing_changed)
        if full_sync_owed:
            await _owe_full_sync(
                connector_registry, connector_id, user_id, org_id, is_admin, logger, indexing_changed=bool(indexing_changed),
            )
        # Save configuration
        signs_out = auth_credentials_changed
        config_saved = await _save_if_unchanged(config_service, config_path, existing_config, new_config)
        if not config_saved:
            logger.error(f"Failed to save config for instance {connector_id}")
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail=action_failed("save this connector's settings")
            )
        logger.info(f"Updated config for instance {connector_id}")
        if auth_credentials_changed:
            await forget_workspace_name(config_service, connector_id)
        # An unreadable config may have held either mode, so naming the workspace over it is announced.
        if opened_to_workspace(existing_config, new_config) or replaced_mode == ACCESS_MODE_WORKSPACE:
            await tell_of_workspace_access(container, instance, connector_id=connector_id, actor_id=user_id, org_id=org_id)
        if auth_updated:
            await _store_config_action_items(request, connector_type, connector_id, _auth_section(cast(object, new_config)), logger)

        # Only cleanup and disable connector if the credentials actually changed.
        # Filters and sync updates don't require re-authentication, so connector can stay active
        if auth_credentials_changed:
            # Cleanup existing connector instance if it exists (auth config changed)
            # User will need to toggle/enable again to re-initialize with new auth config
            note_sign_in_change(connector_id)
            await evict_cached_connector(container, connector_id, logger)

            # Update instance status - mark as configured but not authenticated
            # Connector will be initialized and authenticated when user clicks Enable
            updates = {
                "isConfigured": True,
                "isAuthenticated": False,  # Will be set to True after successful toggle/enable
                "isActive": False,  # Disable if auth config changed - user must re-enable
                "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
                "updatedBy": user_id,
                ConnectorStateKeys.AUTHENTICATED_BY: user_id,
            }
        else:
            # For filters/sync updates, keep connector active and authenticated
            # Only update the timestamp and preserve all other status fields
            updates = {
                "isConfigured": True,
                "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
                "updatedBy": user_id
            }
        if full_sync_owed:
            updates[ConnectorStateKeys.PENDING_FULL_SYNC] = True  # Again, after the save: see _owe_full_sync.
        if indexing_changed:
            # The next full sync de-indexes what the new indexing filters leave out.
            updates[ConnectorStateKeys.INDEXING_FILTERS_CHANGED_AT] = updates["updatedAtTimestamp"]
        updated_instance = await connector_registry.update_connector_instance(
            connector_id=connector_id,
            updates=updates,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin,
            raise_on_error=True,
        )
        if not updated_instance:
            # Gone or no longer the caller's since the read above: a store failure raises instead.
            logger.info("connector.update.not_found connector_id=%s op=config", connector_id)
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )

        return {
            "success": True,
            "config": _config_for_response(new_config, secret_auth_fields),
            "message": "Configuration saved successfully."
        }

    except Exception as e:
        # The new credentials may be stored already (here, or in an app whose write answer was lost): a retry then sees no
        # change and skips the sign-out, leaving the connector active with no tokens. So no failure of such a save answers a
        # 503 (an outage HTTPException, say from the instance update's org edge read, included): a 4xx keeps its answer.
        retry_unsafe = bool(signs_out or saved_app.attempted_app_ids)
        if isinstance(e, HTTPException) and (e.status_code < HttpStatusCode.INTERNAL_SERVER_ERROR.value or not retry_unsafe):
            explained = e if config_saved else saved_app.explain(e)
            if explained is e:
                raise
            raise explained from e
        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="config", connector_id=connector_id)
        error = HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("save this connector's settings")
        )
        if not config_saved:
            error = saved_app.explain(error)
        if retry_unsafe:
            # Not retry_safe, so an outage keeps this a 500 (as _created_but_not_saved).
            error.retry_safe = False  # type: ignore[attr-defined]
        raise error from e

@router.put("/api/v1/connectors/{connector_id}/name", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE)), Depends(keep_connector_inside_connection), Depends(require_connector_not_locked)])
async def update_connector_instance_name(
    connector_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider)
) -> dict[str, Any]:
    """
    Update the display name for a connector instance.

    Args:
        connector_id: Unique instance key
        request: FastAPI request object

    Returns:
        Dictionary with success status and updated instance fields
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry

    try:
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        is_admin = is_request_admin(request)
        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )
        body = await read_json_object(request)
        instance_name = text_field(body, "instanceName")

        if not instance_name:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="instanceName is required"
            )

        # Verify instance exists
        instance = await connector_registry.get_connector_instance(connector_id=connector_id,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin
        )
        if not instance:
            logger.info(f"Connector instance {connector_id} not found or access denied")
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )

        connector_type = instance.get("type", "")
        await check_beta_connector_access(connector_type, request)

        if instance.get("scope") == ConnectorScope.TEAM.value and not is_admin:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only administrators can update team connectors"
            )
        if instance.get("createdBy") != user_id and not is_admin:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only the creator or an administrator can update this connector"
            )
        if instance.get("scope") == ConnectorScope.PERSONAL.value and instance.get("createdBy") != user_id:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only the creator can update this connector"
            )
        updates = {
            "name": instance_name.strip(),
            "updatedBy": user_id
        }

        try:
            updated = await connector_registry.update_connector_instance(
                connector_id=connector_id,
                updates=updates,
                user_id=user_id,
                org_id=org_id,
                is_admin=is_admin,
                raise_on_error=True,
            )
        except ValueError as e:
            # Handle name uniqueness validation error
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=NAME_TAKEN
            ) from e

        if not updated:
            # Gone or no longer the caller's since the read above: a store failure raises instead.
            logger.info("connector.update.not_found connector_id=%s op=rename", connector_id)
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )

        logger.info(f"Updated instance {connector_id} name to '{instance_name}'")

        return {
            "success": True,
            "connector": {
                "_key": connector_id,
                "name": instance_name.strip(),
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="rename", connector_id=connector_id)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("rename this connector")
        ) from e


# ============================================================================
# Common Helper Functions
# ============================================================================


def _get_user_context(request: Request) -> dict[str, Any]:
    """
    Extract and validate user authentication context from request.

    Args:
        request: FastAPI request object

    Returns:
        Dictionary with user_id, org_id, and is_admin

    Raises:
        HTTPException: If user is not authenticated
    """
    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")
    is_admin = is_request_admin(request)

    if not user_id or not org_id:
        raise HTTPException(
            status_code=HttpStatusCode.UNAUTHORIZED.value,
            detail="User not authenticated"
        )

    return {
        "user_id": user_id,
        "org_id": org_id,
        "is_admin": is_admin
    }


def _refuse_sync_of_a_push_source(instance: dict[str, Any]) -> None:
    """A custom source is pushed into: it has no sync to run, to schedule or to run in full."""
    if is_custom_source(instance):
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="A custom source is not synced: content is pushed into it.",
        )


async def _check_custom_source_create(request: Request, connector_type: str, body: dict[str, Any], org_id: str) -> None:
    """Before anything is written: the feature is on, the mode is one there is, no sync settings come with it, and the
    storage in use can keep what is pushed."""
    refuse_where_not_offered()
    if not await is_custom_sources_enabled(request.app.container.config_service(), on_unreadable="raise"):
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value, detail=f"Connector type '{connector_type}' not found in registry"
        )
    if body.get("mode", PUSH_MODE) != PUSH_MODE:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value, detail=f'A custom source can only be made with mode "{PUSH_MODE}".'
        )
    config = body.get(ConnectorRequestKeys.CONFIG)
    if isinstance(config, dict) and config.get("sync"):
        _refuse_sync_of_a_push_source({"type": connector_type})
    if not await UploadStorage(request.app.container.config_service(), logger).can_store(org_id):
        raise refuse_push("not_supported_yet", CANNOT_STORE_MESSAGE)


def _validate_admin_only(*, is_admin: bool, action: str = "perform this action") -> None:
    """
    Validate that user is an administrator.

    Args:
        is_admin: Whether user is admin
        action: Action being performed (for error message)

    Raises:
        HTTPException: If user is not admin
    """
    if not is_admin:
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail=f"Only administrators can {action}"
        )


def _refuse_anothers_personal(instance: dict[str, Any], user_id: str, action: str) -> None:
    """A personal connector is its creator's alone, credentials and content: an administrator, or somebody it is
    shared with, sees it in lists but may not act on it."""
    if instance.get("scope") == ConnectorScope.PERSONAL.value and instance.get("createdBy") != user_id:
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value, detail=f"Only the creator can {action} this connector"
        )


def _validate_connector_permissions(
    instance: dict[str, Any],
    user_id: str,
    *,
    is_admin: bool,
    action: str = "access"
) -> None:
    """
    Validate user permissions for connector instance operations.

    Validates based on connector scope (team/personal) and user role.

    Args:
        instance: Connector instance dictionary
        user_id: User ID performing the action
        is_admin: Whether user is admin
        action: Action being performed (for error messages)

    Raises:
        HTTPException: If user doesn't have permission
    """
    scope = instance.get("scope")
    created_by = instance.get("createdBy")

    # Team connectors require admin access
    if scope == ConnectorScope.TEAM.value and not is_admin:
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail=f"Only administrators can {action} team connectors"
        )

    _refuse_anothers_personal(instance, user_id, action)
    # For any scope: non-creator non-admins cannot access
    if created_by != user_id and not is_admin:
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail=f"Only the creator or an administrator can {action} this connector"
        )


async def _get_and_validate_connector_instance(
    connector_id: str,
    user_context: dict[str, Any],
    connector_registry: ConnectorRegistry,
    logger: logging.Logger,
) -> dict[str, Any]:
    """
    Retrieve connector instance and validate access.

    Args:
        connector_id: Connector instance ID
        user_context: User context from _get_user_context
        connector_registry: Connector registry instance
        logger: Logger instance

    Returns:
        Connector instance dictionary

    Raises:
        HTTPException: If instance not found or access denied
    """
    instance = await connector_registry.get_connector_instance(
        connector_id=connector_id,
        user_id=user_context["user_id"],
        org_id=user_context["org_id"],
        is_admin=user_context["is_admin"]
    )

    if not instance:
        logger.info(f"Connector instance {connector_id} not found or access denied")
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value,
            detail=not_found("This connector")
        )

    return instance


async def _find_oauth_config_in_list(
    oauth_configs: list[dict[str, Any]],
    config_id: str,
    org_id: str,
    logger: logging.Logger,
) -> tuple[dict[str, Any] | None, int | None]:
    """
    Find OAuth config by ID in list with access control.

    Args:
        oauth_configs: List of OAuth configs
        config_id: Config ID to find
        org_id: Organization ID for filtering
        logger: Logger instance

    Returns:
        Tuple of (config dict, index) if found, (None, None) otherwise
    """
    for idx, config in enumerate(oauth_configs):
        # These routes manage the org's apps; a person's own app is not found by them.
        if config.get("_id") == config_id and oauth_app_owner(config) is None:
            config_org_id = config.get("orgId")
            if config_org_id == org_id:
                return config, idx

    return None, None


def _own_oauth_app_index(
    oauth_configs: list[dict[str, Any]],
    config_id: str,
    org_id: str,
    user_id: str | None,
) -> int | None:
    """Where the caller's own personal app with this id is in the list; None when it is not theirs."""
    for idx, config in enumerate(oauth_configs):
        owner = oauth_app_owner(config)
        if config.get("_id") == config_id and config.get("orgId") == org_id and owner is not None and owner == user_id:
            return idx
    return None


def _check_oauth_name_conflict(
    oauth_configs: list[dict[str, Any]],
    name: str,
    org_id: str,
    exclude_index: int | None = None,
    owner_user_id: str | None = None,
) -> None:
    """
    Check if OAuth config name conflicts with existing configs.

    Names are unique per owner: the org's apps among themselves, and each person's own apps
    among theirs. So a person's app never blocks an admin's name, and a 409 never tells anyone
    what another person named their app.

    Args:
        oauth_configs: List of existing OAuth configs
        name: Name to check
        org_id: Organization ID for filtering
        exclude_index: Index to exclude from check (for updates)
        owner_user_id: Owner of the app being named; None for an org app

    Raises:
        HTTPException: If name conflict exists
    """
    for idx, config in enumerate(oauth_configs):
        if idx == exclude_index:
            continue

        if (config.get(OAUTH_INSTANCE_NAME) == name and
            config.get("orgId") == org_id and
            oauth_app_owner(config) == owner_user_id):
            raise HTTPException(
                status_code=HttpStatusCode.CONFLICT.value,
                detail=f"An OAuth configuration with the name '{name}' already exists. Please use a different name."
            )


async def _update_oauth_infrastructure_fields(
    oauth_config: dict[str, Any],
    connector_type: str,
    config_service: ConfigurationService,
    base_url: str
) -> None:
    """
    Ensure OAuth infrastructure fields are present from registry.

    Updates the config dict in-place with missing infrastructure fields.

    Every OAuth app is saved through here, after the fields sent are merged into the stored
    ones: the destinations of the app as it is saved are checked first (400), so one an update
    kept from the stored app (it did not send it) is refused, not kept.

    Args:
        oauth_config: OAuth config dictionary to update
        connector_type: Type of connector
        config_service: Configuration service for endpoints
        base_url: Base URL for OAuth redirects
    """
    _check_oauth_app_urls(connector_type, oauth_config.get(OAuthConfigKeys.CONFIG) or {})

    from app.connectors.core.registry.oauth_config_registry import (
        get_oauth_config_registry,
    )

    oauth_registry = get_oauth_config_registry()
    oauth_registry_config = oauth_registry.get_config(connector_type)

    # The sign-in flow reads the app's top-level authorize and token URLs. One kept from the stored app
    # (an update that did not send it) is checked as the nested ones are, so an http one is refused, not
    # kept; the registry's own default is code, not a stored value.
    registry_defaults = {
        AuthFieldKeys.AUTHORIZE_URL: getattr(oauth_registry_config, "authorize_url", None),
        AuthFieldKeys.TOKEN_URL: getattr(oauth_registry_config, "token_url", None),
    }
    kept_destinations = {
        key: oauth_config[key]
        for key, default in registry_defaults.items()
        if oauth_config.get(key) and oauth_config[key] != default
    }
    try:
        validate_oauth_destinations(connector_type, kept_destinations)
    except ValueError as e:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=str(e)) from e  # user-written message

    if not oauth_registry_config:
        return

    # Update OAuth infrastructure fields if missing.
    # Prefer user-provided URLs from config (e.g. ServiceNow instance URLs) over registry placeholders.
    config_data = oauth_config.get(OAuthConfigKeys.CONFIG) or {}
    if AuthFieldKeys.AUTHORIZE_URL not in oauth_config:
        oauth_config[AuthFieldKeys.AUTHORIZE_URL] = (config_data.get(AuthFieldKeys.AUTHORIZE_URL) or oauth_registry_config.authorize_url)
    if AuthFieldKeys.TOKEN_URL not in oauth_config:
        oauth_config[AuthFieldKeys.TOKEN_URL] = (config_data.get(AuthFieldKeys.TOKEN_URL) or oauth_registry_config.token_url)

    if AuthFieldKeys.REDIRECT_URI not in oauth_config:
        redirect_uri_path = oauth_registry_config.redirect_uri
        if redirect_uri_path:
            oauth_base_url = await resolve_oauth_base_url(config_service, base_url)
            oauth_config[AuthFieldKeys.REDIRECT_URI] = f"{oauth_base_url}/{redirect_uri_path}"
        else:
            oauth_config[AuthFieldKeys.REDIRECT_URI] = ""

    if "scopes" not in oauth_config:
        oauth_config["scopes"] = oauth_registry_config.scopes.to_dict()

    if "tokenAccessType" not in oauth_config and oauth_registry_config.token_access_type:
        oauth_config["tokenAccessType"] = oauth_registry_config.token_access_type

    if "additionalParams" not in oauth_config and oauth_registry_config.additional_params:
        oauth_config["additionalParams"] = oauth_registry_config.additional_params

    if "scopeParameterName" not in oauth_config and oauth_registry_config.scope_parameter_name and oauth_registry_config.scope_parameter_name != "scope":
        oauth_config["scopeParameterName"] = oauth_registry_config.scope_parameter_name

    if "tokenResponsePath" not in oauth_config and oauth_registry_config.token_response_path:
        oauth_config["tokenResponsePath"] = oauth_registry_config.token_response_path

    # Update metadata fields if missing
    if "iconPath" not in oauth_config:
        oauth_config["iconPath"] = oauth_registry_config.icon_path
    if "appGroup" not in oauth_config:
        oauth_config["appGroup"] = oauth_registry_config.app_group
    if "appDescription" not in oauth_config:
        oauth_config["appDescription"] = oauth_registry_config.app_description
    if "appCategories" not in oauth_config:
        oauth_config["appCategories"] = oauth_registry_config.app_categories


# ============================================================================
# OAuth Endpoints
# ============================================================================

async def _build_oauth_flow_config(
    auth_config: dict[str, Any],
    connector_type: str,
    org_id: str,
    config_service: ConfigurationService,
    logger: logging.Logger,
    *,
    container: Any | None = None,
    registry_type: str = "",
    user_id: str | None = None,
    connector: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Build OAuth flow configuration from either shared OAuth config or direct auth config.

    Args:
        auth_config: Connector's auth configuration
        connector_type: Type of connector
        org_id: Organization ID for access control
        config_service: Configuration service instance
        logger: Logger instance
        container: Optional app container
        registry_type: Connector type as registered (spaces kept), for the registry's default URLs
        user_id: The person signing in
        connector: The connector instance being signed in

    Returns:
        OAuth flow configuration dictionary with all necessary fields
    Raises:
        HTTPException: If shared OAuth config is referenced but not found, or is a personal app
            that is not the signing-in person's own app on their own personal connector
    """

    oauth_config_id = auth_config.get("oauthConfigId")
    linked_to_org_app = False

    # Use shared OAuth config if available
    if oauth_config_id:
        oauth_config_path = _get_oauth_config_path(connector_type)
        shared_oauth_config = await resolve_shared_oauth_config_for_flow(
            auth_config,
            oauth_config_id,
            org_id,
            oauth_config_path,
            config_service,
            container=container,
            logger_=logger,
        )
        # The links that let only an owner reach their app are checked on save; this holds a
        # link written any other way to the same rule, and answers like a missing app.
        app_owner = oauth_app_owner(shared_oauth_config)
        if app_owner is not None and not (
            connector is not None
            and connector.get("createdBy") == app_owner
            and _may_link_oauth_app(shared_oauth_config, user_id=user_id or "", connector_scope=connector.get("scope"))
        ):
            logger.error(f"OAuth app for {connector_type} is a personal app this sign-in may not use")
            shared_oauth_config = None
        linked_to_org_app = shared_oauth_config is not None and app_owner is None

        if not shared_oauth_config:
            # The answer names the config; this line names the connector type and org instead (never the id).
            logger.warning(f"Shared OAuth config for {connector_type} not found or access denied (org {org_id})")
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=f"OAuth config {oauth_config_id} not found or access denied"
            )

        # The shared app's client secret is sent to these URLs, so they come from the app
        # (or the registry default it was created from), never from the connector's own auth.
        from app.connectors.core.registry.oauth_config_registry import (
            get_oauth_config_registry,
        )

        registry_oauth = get_oauth_config_registry().get_config(registry_type)
        oauth_flow_config = {
            AuthFieldKeys.AUTHORIZE_URL: shared_oauth_config.get(AuthFieldKeys.AUTHORIZE_URL) or getattr(registry_oauth, "authorize_url", ""),
            AuthFieldKeys.TOKEN_URL: shared_oauth_config.get(AuthFieldKeys.TOKEN_URL) or getattr(registry_oauth, "token_url", ""),
            AuthFieldKeys.REDIRECT_URI: auth_config.get(AuthFieldKeys.REDIRECT_URI) or shared_oauth_config.get(AuthFieldKeys.REDIRECT_URI, ""),
        }

        # Prioritize scopes from connector instance config (auth_config) if they exist
        # This ensures we use the scopes that were set during connector creation/update
        if auth_config.get("scopes"):
            oauth_flow_config["scopes"] = auth_config["scopes"] if isinstance(auth_config["scopes"], list) else []
        else:
            # Fall back to shared OAuth config scopes if not in connector instance config
            # Convert scopes from dict to list based on connector scope
            connector_scope = auth_config.get("connectorScope", ConnectorScope.TEAM.value).lower()
            scopes_data = shared_oauth_config.get("scopes", {})

            if isinstance(scopes_data, dict):
                scope_key_map = {ConnectorScope.PERSONAL.value: "personal_sync", ConnectorScope.TEAM.value: "team_sync", "agent": "agent"}
                scope_key = scope_key_map.get(connector_scope, "team_sync")
                scope_list = scopes_data.get(scope_key, [])
                oauth_flow_config["scopes"] = scope_list if isinstance(scope_list, list) else []
            else:
                oauth_flow_config["scopes"] = scopes_data if isinstance(scopes_data, list) else []

        # Add optional fields
        if "tokenAccessType" in shared_oauth_config:
            oauth_flow_config["tokenAccessType"] = shared_oauth_config["tokenAccessType"]
        if "additionalParams" in shared_oauth_config:
            oauth_flow_config["additionalParams"] = shared_oauth_config["additionalParams"]
        if "scopeParameterName" in shared_oauth_config:
            oauth_flow_config["scopeParameterName"] = shared_oauth_config["scopeParameterName"]
        if "tokenResponsePath" in shared_oauth_config:
            oauth_flow_config["tokenResponsePath"] = shared_oauth_config["tokenResponsePath"]

        # Get OAuth credential fields from config section
        oauth_config_data = shared_oauth_config.get(OAuthConfigKeys.CONFIG, {})
        if oauth_config_data:
            oauth_config_copy = oauth_config_data.copy()
            # Normalize field names
            if AuthFieldKeys.CLIENT_ID_ALT in oauth_config_copy and AuthFieldKeys.CLIENT_ID not in oauth_config_copy:
                oauth_config_copy[AuthFieldKeys.CLIENT_ID] = oauth_config_copy.pop(AuthFieldKeys.CLIENT_ID_ALT)
            if AuthFieldKeys.CLIENT_SECRET_ALT in oauth_config_copy and AuthFieldKeys.CLIENT_SECRET not in oauth_config_copy:
                oauth_config_copy[AuthFieldKeys.CLIENT_SECRET] = oauth_config_copy.pop(AuthFieldKeys.CLIENT_SECRET_ALT)
            if "tenant_id" in oauth_config_copy and AuthFieldKeys.TENANT_ID not in oauth_config_copy:
                oauth_config_copy[AuthFieldKeys.TENANT_ID] = oauth_config_copy.pop("tenant_id")
            oauth_flow_config.update(oauth_config_copy)

        # get_oauth_config derives both URLs from instanceUrl, so only all three missing is fatal.
        if not oauth_flow_config.get(AuthFieldKeys.INSTANCE_URL) and not (
            oauth_flow_config.get(AuthFieldKeys.AUTHORIZE_URL) and oauth_flow_config.get(AuthFieldKeys.TOKEN_URL)
        ):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"OAuth config {oauth_config_id} has no authorize or token URL. Add them to the OAuth app and try again."
            )

        # Preserve connector-specific settings
        if "authType" in auth_config:
            oauth_flow_config["authType"] = auth_config["authType"]
        if "connectorScope" in auth_config:
            oauth_flow_config["connectorScope"] = auth_config["connectorScope"]
        logger.info(f"Using shared OAuth config {oauth_config_id}")
    else:
        # Use connector's auth config directly
        oauth_flow_config = auth_config.copy()

        # Normalize field names for direct config
        if "tenant_id" in oauth_flow_config and AuthFieldKeys.TENANT_ID not in oauth_flow_config:
            oauth_flow_config[AuthFieldKeys.TENANT_ID] = oauth_flow_config.pop("tenant_id")

    # Apply tenant ID substitution for Microsoft OAuth URLs (single-tenant apps)
    # If tenantId is provided in the OAuth config, replace /common with the tenant ID
    tenant_id = oauth_flow_config.get(AuthFieldKeys.TENANT_ID, "").strip()
    if tenant_id:
        base_authorize_url = oauth_flow_config.get(AuthFieldKeys.AUTHORIZE_URL, "")
        base_token_url = oauth_flow_config.get(AuthFieldKeys.TOKEN_URL, "")

        oauth_flow_config[AuthFieldKeys.AUTHORIZE_URL] = _apply_tenant_to_microsoft_oauth_url(base_authorize_url, tenant_id)
        oauth_flow_config[AuthFieldKeys.TOKEN_URL] = _apply_tenant_to_microsoft_oauth_url(base_token_url, tenant_id)

    raw_scopes = oauth_flow_config.get("scopes") or []
    if not isinstance(raw_scopes, list):
        raw_scopes = list(raw_scopes) if raw_scopes else []
    # oauth_flow_config already carries the OAuth app's settings; a value set on
    # the connector itself takes precedence over the app's.
    connector_settings = {k: v for k, v in auth_config.items() if v not in (None, "")}
    oauth_flow_config["scopes"] = _apply_confluence_optional_jira_scope(
        connector_type, {**oauth_flow_config, **connector_settings}, raw_scopes
    )

    try:
        pin_oauth_urls(connector_type, oauth_flow_config)
    except ValueError as e:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=str(e)) from e  # user-written message

    # A person's own connector may carry addresses they typed (a GitLab instance), so its token
    # requests reach public addresses only, unless an org app chosen by an admin vouches for them.
    connector_scope = (connector or {}).get("scope") or auth_config.get("connectorScope")
    if _is_personal_scope(connector_scope) and not linked_to_org_app:
        oauth_flow_config["publicOnly"] = True

    return oauth_flow_config


@router.get("/api/v1/connectors/{connector_id}/oauth/authorize", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE)), Depends(keep_connector_inside_connection)])
async def get_oauth_authorization_url(
    connector_id: str,
    request: Request,
    base_url: str | None = Query(None),
    *,
    desktop: Annotated[bool, Query()] = False,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider)
) -> dict[str, Any]:
    """
    Get OAuth authorization URL for a connector instance.

    Args:
        connector_id: Unique instance key
        request: FastAPI request object
        base_url: Optional base URL for redirect
        graph_provider: Injected graph DB provider

    Returns:
        Dictionary with authorization URL and encoded state

    Raises:
        HTTPException: 400 if OAuth not supported, 404 if instance not found
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry

    try:
        # ============================================================
        # 1. Authentication & Authorization
        # ============================================================
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        is_admin = is_request_admin(request)
        config_service = resolve_config_service(container, org_id)

        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )

        # Get connector instance
        instance = await connector_registry.get_connector_instance(
            connector_id=connector_id,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin
        )
        if not instance:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )

        connector_type = instance.get("type", "").replace(" ", "").upper()
        await check_beta_connector_access(connector_type, request)

        # Verify permissions based on scope
        is_team_connector = instance.get("scope") == ConnectorScope.TEAM.value
        is_creator = instance.get("createdBy") == user_id

        if is_team_connector and not is_admin:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only administrators can get OAuth authorization URL for team connectors"
            )
        if not is_creator and not is_admin:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only the creator or an administrator can get OAuth authorization URL for this connector"
            )
        _refuse_anothers_personal(instance, user_id, "sign in to")

        # Verify OAuth support
        auth_type = (instance.get("authType") or "").upper()
        if auth_type not in [AuthType.OAUTH, AuthType.OAUTH_ADMIN_CONSENT]:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Connector instance does not support OAuth"
            )

        # ============================================================
        # 2. Configuration Retrieval
        # ============================================================
        config_path = _get_config_path_for_instance(connector_id)
        config = await read_oauth_config(config_service, config_path)

        if not config.get(OAuthConfigKeys.AUTH):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="OAuth configuration not found. Please configure first."
            )

        auth_config = config[OAuthConfigKeys.AUTH]
        connector_scope = instance.get(ConnectorRequestKeys.SCOPE, ConnectorScope.TEAM.value).lower()


        # ============================================================
        # 3. Build OAuth Flow Configuration
        # ============================================================
        oauth_flow_config = await _build_oauth_flow_config(
            auth_config=auth_config,
            connector_type=connector_type,
            org_id=org_id,
            config_service=config_service,
            logger=logger,
            container=container,
            registry_type=instance.get("type", ""),
            user_id=user_id,
            connector=instance,
        )

        logger.info(f"Redirect URI: {oauth_flow_config.get(AuthFieldKeys.REDIRECT_URI, '')}")

        # ============================================================
        # 4. Generate Authorization URL
        # ============================================================
        oauth_config = get_oauth_config(oauth_flow_config)
        # Fallback: if scope is empty, use scopes from instance document
        if not oauth_config.scope:
            scopes_list = instance.get("scopes", [])
            if scopes_list and isinstance(scopes_list, list):
                oauth_config.scope = ' '.join(scopes_list)
        logger.info(f"Using {connector_scope} with scopes: {oauth_config.scope}")


        oauth_provider = OAuthProvider(
            config=oauth_config,
            configuration_service=config_service,
            credentials_path=config_path
        )

        try:
            # Generate base authorization URL
            auth_url = await oauth_provider.start_authorization()

            # Apply provider-specific URL modifications
            if connector_type == "ONEDRIVE":
                parsed_url = urlparse(auth_url)
                params = parse_qs(parsed_url.query)
                params["response_mode"] = ["query"]

                if auth_type == "OAUTH_ADMIN_CONSENT":
                    params["prompt"] = ["admin_consent"]

                auth_url = f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}?{urlencode(params, doseq=True)}"

            # Encode state with connector_id for callback routing
            parsed_url = urlparse(auth_url)
            query_params = parse_qs(parsed_url.query)
            original_state = query_params.get("state", [None])[0]

            if not original_state:
                raise ValueError("No state parameter in authorization URL")

            encoded_state = mark_desktop_state(
                _encode_state_with_instance(original_state, connector_id), desktop=desktop
            )
            query_params["state"] = [encoded_state]

            final_auth_url = f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}?{urlencode(query_params, doseq=True)}"

            return {
                "success": True,
                "authorizationUrl": final_auth_url,
                "state": encoded_state
            }

        finally:
            await oauth_provider.close()

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating OAuth URL for {connector_id}: {e}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("start sign-in for this connector")
        ) from e


# Each try is lost only to another write of the connector in between.
_SIGN_OUT_ATTEMPTS = 5


async def _sign_out_failed_sign_in(
    connector_registry: ConnectorRegistry, config_service: ConfigurationService, connector_id: str,
    stored_sign_in: dict[str, Any],
    *, user_id: str, org_id: str, is_admin: bool,
) -> None:
    """Mark the connector signed out after its sign-in failed, unless another sign-in took its place. A sign-in saves its
    credentials, then marks the connector: the connector is read before the credentials are, and written only as it was
    read, so one that finishes at any point in between stays signed in."""
    for _ in range(_SIGN_OUT_ATTEMPTS):
        instance = await connector_registry.get_connector_instance(
            connector_id=connector_id, user_id=user_id, org_id=org_id, is_admin=is_admin,
        )
        if not instance:
            return
        config = await config_service.get_config(_get_config_path_for_instance(connector_id), use_cache=False, raise_on_error=True)
        if not isinstance(config, dict) or (config.get("oauth") or {}) != stored_sign_in:
            return
        seen = instance.get("updatedAtTimestamp")
        if await connector_registry.update_connector_instance(
            connector_id=connector_id, updates={"isAuthenticated": False}, user_id=user_id, org_id=org_id, is_admin=is_admin,
            conditions=(Cond("updatedAtTimestamp", IS_NULL) if seen is None else Cond("updatedAtTimestamp", EQ, seen),),
        ):
            return
    log_event(logger, "connector.oauth_sign_out_not_recorded", level=logging.WARNING, connector_id=connector_id, reason="connector_kept_changing")


@router.get("/api/v1/connectors/oauth/callback", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE))])
async def handle_oauth_callback(
    request: Request,
    code: str | None = Query(None),
    state: str | None = Query(None),
    error: str | None = Query(None),
    base_url: str | None = Query(None),
    graph_provider: IGraphDBProvider = Depends(get_graph_provider)
) -> dict[str, Any]:
    """
    Handle OAuth callback and exchange code for tokens.

    This endpoint processes OAuth callbacks for any connector instance.
    The connector_id is extracted from the encoded state parameter.

    Args:
        request: FastAPI request object
        code: Authorization code from OAuth provider
        state: Encoded state containing connector_id
        error: OAuth error if any
        base_url: Optional base URL for redirects
        graph_provider: Injected graph DB provider

    Returns:
        Dictionary with redirect URL and status
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry

    settings_base_path = await _get_settings_base_path(graph_provider)
    authorized_connector_id = None  # set once the caller passed the checks: only their sign-in may be marked failed
    # handle_callback checks the stored state before anything else, so a failure before it is called proves
    # nothing about this connector's sign-in (a forged or stale callback) and must not mark it signed out.
    exchange_started = False
    base_url = await resolve_oauth_base_url(
        resolve_config_service(container, request.state.user.get("orgId")), base_url
    )
    state = strip_desktop_state(state)

    try:
        # ============================================================
        # 1. Validate OAuth Parameters
        # ============================================================
        # Normalize error values
        if error in ["null", "undefined", "None", ""]:
            error = None

        if error:
            # The raw parameter is anyone's input: only a code a spec defines goes on the line.
            add_request_log_fields(request, oauth_error=authorization_error_code(error))
            mark_request_failure(request, None, error_class=authorization_error_class(error), reason="provider_error")
            return {
                "success": False,
                "error": error,
                "redirect_url": f"{base_url}/connectors/oauth/callback?oauth_error={error}"
            }

        if not code or not state:
            mark_request_failure(request, None, error_class="bad_request", reason="missing_parameters")
            return {
                "success": False,
                "error": "missing_parameters",
                "redirect_url": f"{base_url}/connectors/oauth/callback?oauth_error=missing_parameters"
            }

        # ============================================================
        # 2. Authentication & Decode State
        # ============================================================
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        is_admin = is_request_admin(request)
        config_service = resolve_config_service(container, org_id)

        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )

        # Decode state to extract connector_id
        try:
            state_data = _decode_state_with_instance(state)
            original_state = state_data["state"]
            connector_id = state_data["connector_id"]
        except ValueError:
            # The client's input, not our failure: a client class, and none of the decoder's text.
            mark_request_failure(request, None, error_class="bad_request", reason="invalid_state")
            return {
                "success": False,
                "error": "invalid_state",
                "redirect_url": f"{base_url}/connectors/oauth/callback?oauth_error=invalid_state"
            }

        # A user signing in with their own account to a per-user connector, not the connector's own sign-in.
        from app.connectors.api.user_access_router import (
            complete_user_sign_in,
            is_user_sign_in_state,
        )

        outside_limit = connector_outside_connection(request, connector_id)
        if is_user_sign_in_state(state_data) and not outside_limit:
            return await complete_user_sign_in(
                request, graph_provider, connector_id=connector_id, state=original_state, code=code,
                base_url=base_url, settings_url=f"{base_url}{settings_base_path}",
            )

        # ============================================================
        # 3. Authorization & Configuration Retrieval
        # ============================================================
        # Get connector instance
        instance = None if outside_limit else await connector_registry.get_connector_instance(
            connector_id=connector_id,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin
        )
        if not instance:
            # connector_id comes from the caller's state: kept off the line.
            mark_request_failure(request, None, error_class="not_found", reason="instance_not_found")
            return {
                "success": False,
                "error": "instance_not_found",
                "redirect_url": f"{base_url}/connectors/oauth/callback?oauth_error=instance_not_found"
            }

        connector_type = instance.get("type", "").replace(" ", "")
        await check_beta_connector_access(connector_type, request)

        # Verify permissions based on scope
        is_team_connector = instance.get("scope") == ConnectorScope.TEAM.value
        is_creator = instance.get("createdBy") == user_id

        if is_team_connector and not is_admin:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only administrators can handle OAuth callback for team connectors"
            )
        if not is_creator and not is_admin:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only the creator or an administrator can handle OAuth callback for this connector"
            )
        # Before the exchange: it stores the new credentials over the owner's.
        _refuse_anothers_personal(instance, user_id, "sign in to")
        # Bound only after the checks above (as the toolset callback does): a state naming a connector the
        # caller may not use never puts its id on a line.
        bind_request_log_fields(request, connector_id=connector_id, connector_type=connector_type)
        authorized_connector_id = connector_id

        # Get configuration
        config_path = _get_config_path_for_instance(connector_id)
        config = await read_oauth_config(config_service, config_path)

        if not config.get(OAuthConfigKeys.AUTH):
            mark_request_failure(request, None, error_class="misconfigured", reason="config_not_found")
            return {
                "success": False,
                "error": "config_not_found",
                "redirect_url": f"{base_url}/connectors/oauth/callback?oauth_error=config_not_found"
            }

        auth_config = config[OAuthConfigKeys.AUTH]

        # ============================================================
        # 4. Build OAuth Flow Configuration
        # ============================================================
        try:
            oauth_flow_config = await _build_oauth_flow_config(
                auth_config=auth_config,
                connector_type=connector_type,
                org_id=org_id,
                config_service=config_service,
                logger=logger,
                container=container,
                registry_type=instance.get("type", ""),
                user_id=user_id,
                connector=instance,
            )
        except HTTPException:
            # Only its shared-config lookup logs a cause; the line says which step failed.
            mark_request_failure(request, None, error_class="misconfigured", reason="oauth_config_fetch_error")
            return {
                "success": False,
                "error": "oauth_config_fetch_error",
                "redirect_url": f"{base_url}/connectors/oauth/callback?oauth_error=oauth_config_fetch_error"
            }

        # A connector set up without an OAuth app (e.g. with a token) has nothing to exchange the code with.
        if not oauth_flow_config.get(AuthFieldKeys.CLIENT_ID) or AuthFieldKeys.CLIENT_SECRET not in oauth_flow_config:
            mark_request_failure(request, None, error_class="misconfigured", reason="oauth_config_fetch_error")
            return {
                "success": False,
                "error": "oauth_config_fetch_error",
                "redirect_url": f"{base_url}/connectors/oauth/callback?oauth_error=oauth_config_fetch_error"
            }

        logger.info(f"Callback redirect URI: {oauth_flow_config.get(AuthFieldKeys.REDIRECT_URI, '')}")

        # ============================================================
        # 5. Exchange Code for Token
        # ============================================================
        oauth_config = get_oauth_config(oauth_flow_config)
        oauth_provider = OAuthProvider(
            config=oauth_config,
            configuration_service=config_service,
            credentials_path=config_path
        )

        exchange_started = True
        try:
            token = await oauth_provider.handle_callback(code, original_state)
        finally:
            await oauth_provider.close()

        if not token or not token.access_token:
            mark_request_failure(request, None, error_class="internal", reason="invalid_token")
            return {
                "success": False,
                "error": "invalid_token",
                "redirect_url": f"{base_url}{settings_base_path}?oauth_error=invalid_token"
            }

        # The provider's token fields (scopes, uid, account_id, team_id) stay off the logs: this route serves every
        # connector and can't tell an opaque id from a login.
        add_request_log_fields(request, has_refresh_token=bool(token.refresh_token))
        # Kept for people who later connect their own account and must pick this workspace (Notion only names it here).
        await save_workspace_name(
            config_service, connector_id, getattr(token, "workspace_id", None), getattr(token, "workspace_name", None)
        )

        # ============================================================
        # 6. Post-Processing: Cache, Token Refresh, Status Update
        # ============================================================
        # Refresh configuration cache
        try:
            # A read that skips the cache puts the stored value back in it; nothing needs writing.
            updated_config = await config_service.get_config(config_path, use_cache=False)
            if isinstance(updated_config, dict):
                logger.info(f"Refreshed config cache for instance {connector_id}")
        except SecretUnavailable:
            raise
        except Exception as cache_err:
            logger.warning(f"Could not refresh config cache: {cache_err}")

        # Schedule token refresh
        try:
            from app.connectors.core.base.token_service.startup_service import (
                startup_service,
            )
            refresh_service = startup_service.get_token_refresh_service()

            refresh_kwargs = schedule_token_refresh_kwargs(org_id)
            if refresh_service:
                await refresh_service.schedule_token_refresh(
                    connector_id, connector_type, token, **refresh_kwargs
                )
                logger.info(f"✅ Scheduled token refresh for instance {connector_id}")
            else:
                # Fallback: create temporary service
                logger.warning("⚠️ Token refresh service not initialized, using temporary service")
                from app.connectors.core.base.token_service.token_refresh_service import (
                    TokenRefreshService,
                )
                temp_service = TokenRefreshService(config_service, graph_provider)
                await temp_service.schedule_token_refresh(
                    connector_id, connector_type, token, **refresh_kwargs
                )
                logger.info("✅ Scheduled token refresh using temporary service")
        except Exception as sched_err:
            logger.error(f"❌ Could not schedule token refresh for {connector_id}: {sched_err}", exc_info=True)

        # Update instance authentication status
        # The user completing the consent is the one whose source account the token belongs to
        updates = {
            "isAuthenticated": True,
            ConnectorStateKeys.AUTHENTICATED_BY: user_id,
            CREDENTIALS_REVOKED_AT: None,  # signed in again: the revoked credentials no longer hide its records
            "updatedAtTimestamp": get_epoch_timestamp_in_ms()
        }
        # The registry answers None for a graph failure rather than raising.
        if not await connector_registry.update_connector_instance(
            connector_id=connector_id,
            updates=updates,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin,
            # A notice still owed for the revoked sign-in this replaces would tell its owner it is off after they signed in.
            unset=(ConnectorStateKeys.SWITCH_OFF_NOTICE_PENDING_AT,),
        ):
            raise OAuthStoreUnavailableError("The connector's sign-in could not be recorded")
        await notify_connector_permissions_changed(connector_id, org_id)  # the revoked time is cleared: the gate's input moved
        logger.info(f"Instance {connector_id} marked as authenticated")

        return {
            "success": True,
            "redirect_url": f"{base_url}{settings_base_path}/{connector_id}"
        }

    except SecretUnavailable:
        raise
    except Exception as e:
        reason = "temporarily_unavailable" if isinstance(e, OAuthStoreUnavailableError) else "server_error"
        # Text-free: the exchange's errors quote the token URL with its query and the provider's answer.
        mark_request_failure(request, e, error_class=token_endpoint_error_class(e), reason=reason, include_error_text=False)

        # A refused caller, a callback for another sign-in, or our own store failing leaves the connector as it was.
        if (
            authorized_connector_id
            and exchange_started
            and not isinstance(e, (OAuthStateError, OAuthStoreUnavailableError))
        ):
            try:
                await _sign_out_failed_sign_in(
                    connector_registry, config_service, authorized_connector_id, oauth_provider.stored_sign_in,
                    user_id=user_id, org_id=org_id, is_admin=is_admin,
                )
            except Exception as sign_out_failed:
                log_failure(logger, "connector.oauth_sign_out_not_recorded", sign_out_failed, include_error_text=False,
                            connector_id=authorized_connector_id)

        error_message = extract_oauth_error_message(e)
        return {
            "success": False,
            "error": reason,
            "error_message": error_message,
            "redirect_url": f"{base_url}/connectors/oauth/callback?oauth_error={reason}"
        }


# ============================================================================
# Filter Endpoints
# ============================================================================

async def _get_connector_filter_options_from_config(
    connector_type: str,
    connector_config: dict[str, Any],
    token_or_credentials: dict[str, Any],
    config_service: dict[str, Any]
) -> dict[str, Any]:
    """
    Get filter options for a connector by calling dynamic endpoints.

    Args:
        connector_type: Type of the connector
        connector_config: Connector configuration
        token_or_credentials: OAuth token or credentials
        config_service: Configuration service instance

    Returns:
        Dictionary of available filter options
    """
    try:
        filter_endpoints = connector_config.get(ConnectorRequestKeys.CONFIG, {}).get("filters", {}).get("endpoints", {})

        if not filter_endpoints:
            return {}

        filter_options = {}

        for filter_type, endpoint in filter_endpoints.items():
            try:
                if endpoint == "static":
                    options = await _get_static_filter_options(
                        connector_type,
                        filter_type
                    )
                    filter_options[filter_type] = options
                else:
                    options = await _fetch_filter_options_from_api(
                        endpoint,
                        filter_type,
                        token_or_credentials,
                        connector_type
                    )
                    if options:
                        filter_options[filter_type] = options

            except Exception as e:
                logger.warning(f"Error fetching {filter_type} for {connector_type}: {e}")
                filter_options[filter_type] = await _get_static_filter_options(
                    connector_type,
                    filter_type
                )

        return filter_options

    except Exception as e:
        logger.error(f"Error getting filter options for {connector_type}: {e}")
        return await _get_fallback_filter_options(connector_type)


async def _fetch_filter_options_from_api(
    endpoint: str,
    filter_type: str,
    token_or_credentials: dict[str, Any],
    connector_type: str
) -> list[dict[str, str]]:
    """
    Fetch filter options from a dynamic API endpoint.

    Args:
        endpoint: API endpoint URL
        filter_type: Type of filter
        token_or_credentials: Authentication token or credentials
        connector_type: Type of connector

    Returns:
        List of filter options with value and label
    """
    import aiohttp

    headers = {}

    # Set up authentication headers
    if hasattr(token_or_credentials, "access_token"):
        headers["Authorization"] = f"Bearer {token_or_credentials.access_token}"
    elif isinstance(token_or_credentials, dict):
        if OAuthConfigKeys.ACCESS_TOKEN in token_or_credentials:
            headers["Authorization"] = f"Bearer {token_or_credentials[OAuthConfigKeys.ACCESS_TOKEN]}"
        elif "api_token" in token_or_credentials:
            headers["Authorization"] = f"Bearer {token_or_credentials['api_token']}"
        elif "token" in token_or_credentials:
            headers["Authorization"] = f"Bearer {token_or_credentials['token']}"

    try:
        async with aiohttp.ClientSession(**aiohttp_tracing("connector_source")) as session:
            async with session.get(endpoint, headers=headers) as response:
                if response.status == HttpStatusCode.SUCCESS.value:
                    data = await response.json()
                    return _parse_filter_response(data, filter_type, connector_type)
                else:
                    logger.warning(
                        f"API call failed for {filter_type}: {response.status}"
                    )
                    return []
    except Exception as e:
        logger.error(f"Error fetching filter options from API: {e}")
        return []


def _parse_filter_response(
    data: dict[str, Any],
    filter_type: str,
    connector_type: str
) -> list[dict[str, str]]:
    """
    Parse API response to extract filter options.

    Args:
        data: API response data
        filter_type: Type of filter being parsed
        connector_type: Type of connector

    Returns:
        List of filter options with value and label
    """
    options = []

    try:
        connector_upper = connector_type.upper()

        if connector_upper == "GMAIL" and filter_type == "labels":
            labels = data.get("labels", [])
            options.extend(
                [{"value": label["id"], "label": label["name"]} for label in labels if label.get("type") == "user"]
            )

        elif connector_upper == "DRIVE" and filter_type == "folders":
            files = data.get("files", [])
            options.extend([{"value": f["id"], "label": f["name"]} for f in files])

        elif connector_upper == "ONEDRIVE" and filter_type == "folders":
            items = data.get("value", [])
            options.extend(
                [{"value": item["id"], "label": item["name"]} for item in items if item.get("folder")]
            )

        elif connector_upper == "SLACK" and filter_type == "channels":
            channels = data.get("channels", [])
            options.extend(
                [{"value": ch["id"], "label": f"#{ch['name']}"} for ch in channels if not ch.get("is_archived")]
            )

        elif connector_upper == "CONFLUENCE" and filter_type == "spaces":
            spaces = data.get("results", [])
            options.extend([{"value": space["key"], "label": space["name"]} for space in spaces])

    except Exception as e:
        logger.error(f"Error parsing {filter_type} response: {e}")

    return options


async def _get_static_filter_options(
    connector_type: str,
    filter_type: str
) -> list[dict[str, str]]:
    """
    Get static filter options for connectors.

    Args:
        connector_type: Type of connector
        filter_type: Type of filter

    Returns:
        List of static filter options
    """
    if filter_type == "fileTypes":
        return [
            {"value": "document", "label": "Documents"},
            {"value": "spreadsheet", "label": "Spreadsheets"},
            {"value": "presentation", "label": "Presentations"},
            {"value": "pdf", "label": "PDFs"},
            {"value": "image", "label": "Images"},
            {"value": "video", "label": "Videos"}
        ]
    elif filter_type == "contentTypes":
        return [
            {"value": "page", "label": "Pages"},
            {"value": "blogpost", "label": "Blog Posts"},
            {"value": "comment", "label": "Comments"},
            {"value": "attachment", "label": "Attachments"}
        ]

    return []


async def _get_fallback_filter_options(
    connector_type: str
) -> dict[str, list[dict[str, str]]]:
    """
    Get hardcoded fallback filter options when dynamic fetching fails.

    Args:
        connector_type: Type of connector

    Returns:
        Dictionary of fallback filter options
    """
    fallback_options = {
        "GMAIL": {
            "labels": [
                {"value": "INBOX", "label": "Inbox"},
                {"value": "SENT", "label": "Sent"},
                {"value": "DRAFT", "label": "Draft"},
                {"value": "SPAM", "label": "Spam"},
                {"value": "TRASH", "label": "Trash"}
            ]
        },
        "DRIVE": {
            "fileTypes": [
                {"value": "document", "label": "Documents"},
                {"value": "spreadsheet", "label": "Spreadsheets"},
                {"value": "presentation", "label": "Presentations"},
                {"value": "pdf", "label": "PDFs"},
                {"value": "image", "label": "Images"},
                {"value": "video", "label": "Videos"}
            ]
        },
        "ONEDRIVE": {
            "fileTypes": [
                {"value": "document", "label": "Documents"},
                {"value": "spreadsheet", "label": "Spreadsheets"},
                {"value": "presentation", "label": "Presentations"},
                {"value": "pdf", "label": "PDFs"},
                {"value": "image", "label": "Images"},
                {"value": "video", "label": "Videos"}
            ]
        },
        "SLACK": {
            "channels": [
                {"value": "general", "label": "#general"},
                {"value": "random", "label": "#random"}
            ]
        },
        "CONFLUENCE": {
            "spaces": [
                {"value": "DEMO", "label": "Demo Space"},
                {"value": "DOCS", "label": "Documentation"}
            ]
        }
    }

    return fallback_options.get(connector_type.upper(), {})


@router.get("/api/v1/connectors/{connector_id}/filters", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ)), Depends(keep_connector_inside_connection)])
async def get_connector_instance_filters(
    connector_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider)
) -> dict[str, Any]:
    """
    Get filter options for a connector instance.

    Args:
        connector_id: Unique instance key
        request: FastAPI request object
        graph_provider: Injected graph DB provider

    Returns:
        Dictionary with available filter options

    Raises:
        HTTPException: 400 for auth issues, 404 if instance not found
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry

    try:
        # Get and validate user context
        user_context = _get_user_context(request)

        # Get and validate connector instance
        instance = await _get_and_validate_connector_instance(
            connector_id, user_context, connector_registry, logger
        )

        connector_type = instance.get("type", "")
        await check_beta_connector_access(connector_type, request)

        # Validate permissions
        _validate_connector_permissions(
            instance, user_context["user_id"],
            is_admin=user_context["is_admin"],
            action="get filter options for"
        )

        # Get connector metadata
        connector_config = await connector_registry.get_connector_metadata(connector_type)
        if not connector_config:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=f"Connector type {connector_type} not found"
            )

        # Get credentials based on auth type
        config_service = resolve_config_service(container, user_context["org_id"])
        config_path = _get_config_path_for_instance(connector_id)
        config = await await_or_503(read_oauth_config(config_service, config_path))

        auth_type = (instance.get("authType") or "").upper()
        token_or_credentials = None

        if auth_type == AuthType.OAUTH:
            if not config or not config.get(OAuthConfigKeys.CREDENTIALS):
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail="OAuth credentials not found. Please authenticate first."
                )
            token_or_credentials = OAuthToken.from_dict(config[OAuthConfigKeys.CREDENTIALS])

        else:
            # Every other auth type (API token, basic auth, access keys, ...) keeps its
            # settings in the instance's auth section.
            if not config or (auth_type != AuthType.NONE and not config.get(OAuthConfigKeys.AUTH)):
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail="Configuration not found. Please configure first."
                )
            token_or_credentials = config.get(OAuthConfigKeys.AUTH) or {}

        # Get filter options
        filter_options = await _get_connector_filter_options_from_config(
            connector_type,
            connector_config,
            token_or_credentials,
            config_service
        )

        return {
            "success": True,
            "filterOptions": filter_options
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting filter options for {connector_id}: {e}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load what this connector syncs")
        ) from e


# Saved values one filter options call may look up (``ids``).
MAX_FILTER_LABEL_IDS = 100
# How long a filter list waits for a source that does not answer, before it says so. Only for these types,
# whose calls retry for minutes and read it (``person_waits``).
FILTER_OPTIONS_WAIT_SECONDS = 15.0
_FILTER_OPTIONS_WAIT_TYPES = frozenset({"github", "github teams", "gitlab", "gitlab personal"})


@router.get("/api/v1/connectors/{connector_id}/filters/{filter_key}/options", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ)), Depends(keep_connector_inside_connection)])
async def get_filter_field_options(
    connector_id: str,
    filter_key: str,
    request: Request,
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    search: str | None = Query(None, description="Search text to filter options"),
    cursor: str | None = Query(None, description="Cursor for cursor-based pagination (API-specific)"),
    context_group_path: Annotated[
        list[str] | None,
        Query(
            alias="contextGroupPath",
            description=(
                "Repeat for each GitLab group namespace path. When set, project_ids "
                "options are limited to repositories under these groups (GitLab only)."
            ),
        ),
    ] = None,
    exclude_context_group_path: Annotated[
        list[str] | None,
        Query(
            alias="excludeContextGroupPath",
            description=(
                "Repeat for each GitLab group namespace path to exclude. When set, "
                "project_ids options omit repositories under these groups (GitLab only). "
                "Mutually exclusive with `contextGroupPath`."
            ),
        ),
    ] = None,
    ids: Annotated[
        list[str] | None,
        Query(
            description=(
                "Repeat for each saved value to look up instead of listing options: the answer holds one option "
                f"per value that still names something, and `missing` lists the rest (at most {MAX_FILTER_LABEL_IDS})."
            ),
        ),
    ] = None,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider)
) -> dict[str, Any]:
    """
    Get dynamic options for a specific filter field with pagination support.

    This endpoint fetches the initialized connector instance from the container
    and calls its get_filter_options() method.

    Args:
        connector_id: Unique connector instance key
        filter_key: Filter field name (e.g., "space_keys", "page_ids")
        request: FastAPI request object
        page: Page number for pagination (default: 1)
        limit: Number of items per page (default: 20, max: 100)
        search: Optional search text to filter options
        graph_provider: Injected graph DB provider

    Returns:
        Dictionary with options and pagination info:
        {
            "success": True,
            "options": [{"id": "...", "value": "...", "label": "..."}],
            "pagination": {
                "page": 1,
                "limit": 20,
                "hasMore": True
            }
        }

    Raises:
        HTTPException: 400/401/403/404 for various error conditions
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry

    try:
        # Get and validate user context
        user_context = _get_user_context(request)

        # Get and validate connector instance
        instance = await _get_and_validate_connector_instance(
            connector_id, user_context, connector_registry, logger
        )

        # Check if connector is configured (has credentials)
        if instance.get("authType", "") == AuthType.OAUTH and not instance.get("isAuthenticated", False):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Connector is not authenticated. Please configure the connector with valid credentials first."
            )

        connector_type = instance.get("type", "")
        await check_beta_connector_access(connector_type, request)

        # Validate permissions
        _validate_connector_permissions(
            instance, user_context["user_id"],
            is_admin=user_context["is_admin"],
            action="access filter options for"
        )

        # Get connector metadata
        metadata = await connector_registry.get_connector_metadata(connector_type)
        if not metadata:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=f"Connector type {connector_type} not found"
            )

        # Find filter configuration
        filter_config = _find_filter_field_config(metadata, filter_key)
        if not filter_config:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=f"Filter field not found for connector {connector_type}"
            )

        # Check if filter supports dynamic options
        option_source_type = filter_config.get("optionSourceType", "manual")
        if option_source_type != "dynamic":
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"Filter field '{filter_key}' does not support dynamic options (type: {option_source_type})"
            )

        # Get or initialize connector from container
        # get connector from container, if not found, initialize it
        connector = _get_connector_from_container(container, connector_id)
        waiting = (
            PersonWaiting(FILTER_OPTIONS_WAIT_SECONDS) if connector_type.casefold() in _FILTER_OPTIONS_WAIT_TYPES
            else contextlib.nullcontext()
        )
        if not connector:
            # Connector not in container, try to initialize it
            with waiting:
                connector = await _ensure_connector_initialized(
                    container=container,
                    connector_id=connector_id,
                    connector_type=connector_type,
                    connector_registry=connector_registry,
                    graph_provider=graph_provider,
                    user_id=user_context["user_id"],
                    org_id=user_context["org_id"],
                    is_admin=user_context["is_admin"],
                    logger=logger
                )

            # If still None, it means Gmail/Drive which don't support filter options via this endpoint
            if not connector:
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail=f"Connector instance {connector_id} ({connector_type}) does not support filter options via this endpoint."
                )

        # Optional request context for dependent filter options (e.g. GitLab project list scoped by group)
        scope_paths = [p for p in (context_group_path or []) if p and str(p).strip()]
        exclude_paths = [
            p for p in (exclude_context_group_path or []) if p and str(p).strip()
        ]
        # On the shared connector, yet read back only by this request (BaseConnector), so with none as well.
        setattr(connector, "_request_filter_context_group_paths", scope_paths)
        setattr(connector, "_request_filter_context_exclude_group_paths", exclude_paths)
        wanted = list(dict.fromkeys(v for v in (ids or []) if v and v.strip()))
        if len(wanted) > MAX_FILTER_LABEL_IDS:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"Look up at most {MAX_FILTER_LABEL_IDS} values at once.",
            )
        try:
            if wanted:
                response = await _filter_option_labels(connector, filter_key, wanted, limit)
            else:
                with waiting:
                    response = await connector.get_filter_options(
                        filter_key=filter_key,
                        page=page,
                        limit=limit,
                        search=search,
                        cursor=cursor,
                    )
        except HTTPException:
            raise
        except Exception as e:
            mapped = (isinstance(e, ConnectorInitError) and outage_status_for(e)) or connection_failure(
                e, connector=connector.display_name
            )
            if mapped is None:
                raise
            _log_mapped_failure(logger, "connector.filter_options_failed", e, mapped, connector_id=connector_id)
            raise mapped from e

        # Return response as dictionary for JSON serialization
        return response.to_dict()

    except HTTPException:
        raise
    except Exception as e:
        log_failure(logger, "connector.filter_options_failed", e, connector_id=connector_id, filter_key=filter_key)

        # Raise as HTTP 500 for proper error tracking and monitoring
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load the options for this filter")
        ) from e


def _get_connector_from_container(container: ConnectorAppContainer, connector_id: str) -> BaseConnector | None:
    """
    Get connector instance from app_container.
    """
    connector_key = f"{connector_id}_connector"

    if hasattr(container, connector_key):
        return getattr(container, connector_key)()
    elif hasattr(container, 'connectors_map'):
        return container.connectors_map.get(connector_id)

    return None


async def _filter_option_labels(
    connector: BaseConnector, filter_key: str, values: list[str], limit: int,
) -> FilterOptionsResponse:
    """The saved values' labels; ``missing`` is None when the connector cannot look them up."""
    found = await connector.get_filter_option_labels(filter_key, values)
    if found is None:
        return FilterOptionsResponse(success=True, options=[], page=1, limit=limit, has_more=False)
    named = {option.id for option in found}
    return FilterOptionsResponse(
        success=True, options=found, page=1, limit=limit, has_more=False,
        missing=[value for value in values if value not in named],
    )


def _find_filter_field_config(
    metadata: dict[str, Any],
    filter_key: str
) -> dict[str, Any] | None:
    """Find filter field configuration in connector metadata."""
    filters_config = metadata.get(ConnectorRequestKeys.CONFIG, {}).get("filters", {})

    for category in ["sync", "indexing"]:
        schema = filters_config.get(category, {}).get("schema", {})
        fields = schema.get("fields", [])

        for field in fields:
            if field.get("name") == filter_key:
                return field

    return None


@router.post("/api/v1/connectors/{connector_id}/filters", deprecated=True, dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE)), Depends(keep_connector_inside_connection), Depends(require_connector_not_locked)])
async def save_connector_instance_filters(
    connector_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider)
) -> dict[str, Any]:
    """
    Save filter selections for a connector instance.

    Deprecated: the app saves filters through
    ``PUT /api/v1/connectors/{connector_id}/config/filters-sync``, which takes
    ``{sync?, filters?: {sync, indexing}}`` and refuses while the connector is active.
    What this route saves lands in ``filters.values``, which sync doesn't read. Removed in a later release.

    Args:
        connector_id: Unique instance key
        request: FastAPI request object
        graph_provider: Injected graph DB provider

    Returns:
        Dictionary with success status

    Raises:
        HTTPException: 400 if no filters provided, 404 if instance not found
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry
    logger.warning(
        "Deprecated POST /api/v1/connectors/%s/filters was called; use PUT "
        "/api/v1/connectors/%s/config/filters-sync with {sync?, filters?: {sync, indexing}} "
        "while the connector is disabled",
        connector_id,
        connector_id,
    )

    try:
        # Get and validate user context
        user_context = _get_user_context(request)

        body = await read_json_object(request)
        filter_selections = body.get("filters", {})

        if not filter_selections:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="No filter selections provided"
            )

        # Get and validate connector instance
        instance = await _get_and_validate_connector_instance(
            connector_id, user_context, connector_registry, logger
        )

        connector_type = instance.get("type", "")
        await check_beta_connector_access(connector_type, request)

        # Validate permissions
        _validate_connector_permissions(
            instance, user_context["user_id"],
            is_admin=user_context["is_admin"],
            action="save filter options for"
        )
        # Get current config
        config_service = resolve_config_service(container, user_context["org_id"])
        config_path = _get_config_path_for_instance(connector_id)
        # A copy: the config service hands out its cached object, which must change only
        # once the new config is stored.
        stored_config = await read_oauth_config(config_service, config_path)
        config = copy.deepcopy(stored_config)

        if not config:
            logger.error("Configuration not found. Please configure first.")
            config = {}

        # Update filters
        if "filters" not in config:
            logger.error("Filters not found. Please configure first.")
            config["filters"] = {}

        config["filters"]["values"] = filter_selections

        # Save updated config
        await _save_if_unchanged(config_service, config_path, stored_config, config)

        logger.info(f"Saved filter selections for instance {connector_id}")

        return {
            "success": True,
            "message": "Filter selections saved successfully"
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error saving filter selections for {connector_id}: {e}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("save what this connector syncs")
        ) from e


def _org_of(connector_instance: dict[str, Any]) -> str | None:
    """The organization a stored connector belongs to."""
    return connector_instance.get("orgId")


def _refuse_file_read(connector_instance: dict[str, Any] | None, org_id: str, *, loaded: bool = False) -> None:
    """Refuse the file of a connector that is gone or another organization's (404), or being deleted (409); of one not
    in memory, also one that is switched off."""
    refuse_connector_state(connector_instance, loaded=loaded)
    if _org_of(connector_instance) not in (None, "", org_id):
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This connector"))
    _check_connector_not_deleting(connector_instance)


async def _get_streaming_connector(
    container: ConnectorAppContainer,
    connector_id: str,
    connector_instance: dict[str, Any],
    connector_registry: ConnectorRegistry,
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
    *,
    is_admin: bool,
    logger: logging.Logger,
) -> BaseConnector:
    """Return a connector from memory, or lazy-initialize it when sync is enabled."""
    _refuse_file_read(connector_instance, org_id, loaded=connector_id in getattr(container, "connectors_map", {}))
    connector_display_name = connector_instance.get("name", "connector")
    # Look up exclusively via connectors_map — the DI-provider key pattern
    # ({connector_id}_connector) is not used for the streaming paths.
    connector_obj: BaseConnector | None = None
    if hasattr(container, "connectors_map"):
        connector_obj = container.connectors_map.get(connector_id)
    if connector_obj:
        _tag_instance_name(connector_obj, connector_display_name)
        return connector_obj

    connector_type = connector_instance.get("type", "")

    logger.info(
        "Connector %s not in memory — lazy-initializing for streaming",
        connector_id,
    )
    # The caller has checked that the reader may open this file.
    connector_obj = await _ensure_connector_initialized(
        container=container,
        connector_id=connector_id,
        connector_type=connector_type,
        connector_registry=connector_registry,
        graph_provider=graph_provider,
        user_id=user_id,
        org_id=org_id,
        is_admin=is_admin,
        logger=logger,
        for_file_read=True,
    )
    if not connector_obj:
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            detail=(
                f"The connector '{connector_display_name}' is currently disabled. "
                "Enable it from Connector Settings and try again."
            ),
        )
    _tag_instance_name(connector_obj, connector_display_name)
    return connector_obj


def _tag_instance_name(connector_obj: BaseConnector, name: str | None) -> None:
    """Give the connector the user's name for *this* connection.

    Connector objects are cached per connector_id in ``connectors_map``, so
    several instances of one type share a class but not an identity — a
    Collections error has to say "Engineering Docs", not "Collections".
    Assignment is idempotent and picks up renames on the next request.
    """
    if name and name != "connector":
        connector_obj.instance_name = name


async def _send_revert_disabled(
    producer: Any,  # noqa: ANN401 - the container's messaging producer
    enabled: dict[str, Any],
    toggle_seq: int,
    logger: logging.Logger,
) -> None:
    """Send the appDisabled of a reverted on, numbered by the revert. Never raises."""
    message = {
        "eventType": "appDisabled",
        "payload": {**enabled["payload"], ConnectorStateKeys.TOGGLE_SEQ: toggle_seq},
        "timestamp": get_epoch_timestamp_in_ms(),
    }
    try:
        await producer.send_message(topic="entity-events", message=message)
    except Exception:
        logger.exception(
            f"Could not send appDisabled for connector {enabled['payload'].get('connectorId')} "
            "after reverting its enable; a sync it had running may go on until the next toggle"
        )


def _handed_off(stored: dict[str, Any]) -> bool:
    """Whether the connector's last toggle was an on whose appEnabled was published and recorded."""
    seq = stored.get(ConnectorStateKeys.TOGGLE_SEQ)
    return seq is not None and stored.get(ConnectorStateKeys.HANDED_OFF_SEQ) == seq


async def _revert_toggle(
    graph_provider: IGraphDBProvider,
    connector_id: str,
    stored: dict[str, Any],
    status_field: str,
    owner_updates: dict[str, Any],
    *,
    previous: bool,
    written_at: int | None,
    logger: logging.Logger,
    toggle_seq: int | None = None,
) -> bool:
    """Restore the pre-toggle state unless a newer write has landed since.

    Given the number the toggle took, the revert takes the next one. A reverted on's
    appDisabled, sent under it, is then not mistaken for a superseded one; a reverted
    off's own appDisabled, which the broker may have taken before the publish raised,
    is: applied late, it would stop the sync of a connector the revert put back on
    and removed the off marker from.

    ``stored`` is the connector as stored before the toggle, not the API view,
    which leaves out fields the toggle writes (the admin-off marker).

    Returns whether the revert was applied. Never raises, so the caller's error
    propagates.
    """
    reverted: dict[str, Any] = {
        status_field: previous,
        "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
        **{key: stored.get(key) for key in owner_updates},
    }
    expected: dict[str, Any] = {"updatedAtTimestamp": written_at}
    if toggle_seq is not None:
        reverted[ConnectorStateKeys.TOGGLE_SEQ] = toggle_seq + 1
        expected[ConnectorStateKeys.TOGGLE_SEQ] = toggle_seq
        # Only when no other toggle landed between this one's read of ``stored`` and the number it took: else ``stored`` is not
        # the state this revert restores, and the records stay hidden rather than shown on a handoff nobody vouched for.
        if status_field == "isActive" and previous and _handed_off(stored) and stored[ConnectorStateKeys.TOGGLE_SEQ] == toggle_seq - 1:
            # The on this revert restores had handed off its sync, which the late off never stopped (its appDisabled is
            # superseded by the new number): it stays handed off, so a retried on can still clear a marker it left.
            reverted[ConnectorStateKeys.HANDED_OFF_SEQ] = toggle_seq + 1
    try:
        # Toggles flip, so a stale revert can undo a newer successful one; the
        # version check is part of the write so nothing can land in between.
        if written_at is None or not await graph_provider.update_node_fields_if_match(
            connector_id,
            CollectionNames.APPS.value,
            reverted,
            expected,
        ):
            logger.warning(
                f"Not reverting {status_field} for connector {connector_id}: "
                "it changed after this toggle was written"
            )
            return False
        return True
    except Exception:
        logger.exception(f"Could not revert {status_field} for connector {connector_id}")
        return False


async def _ensure_connector_initialized(
    container: ConnectorAppContainer,
    connector_id: str,
    connector_type: str,
    connector_registry: ConnectorRegistry,
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
    *,
    is_admin: bool,
    logger: logging.Logger,
    for_file_read: bool = False,
) -> BaseConnector | None:
    """Return the live connector for ``connector_id``, building it at most once.

    Concurrent callers all miss the ``connectors_map`` check and would each
    build their own instance — every one with its own HTTP client and its own
    ResiliencePolicy, multiplying the connector's rate limit by the number of
    racers. The lock lets the first caller build while the rest wait and then
    re-check.
    """
    if hasattr(container, "connectors_map") and connector_id in container.connectors_map:
        return container.connectors_map.get(connector_id)

    lock = connector_init_lock(connector_id)
    try:
        # Another caller may be starting it, with nobody waiting there. Giving up here leaves that start alone.
        async with asyncio.timeout(person_waits()):
            await lock.acquire()
    except TimeoutError as e:
        raise connection_failure(e) from e
    try:
        return await _build_and_store_connector(
            container=container,
            connector_id=connector_id,
            connector_type=connector_type,
            connector_registry=connector_registry,
            graph_provider=graph_provider,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin,
            logger=logger,
            for_file_read=for_file_read,
        )
    finally:
        lock.release()


def _changed_while_loading() -> HTTPException:
    return HTTPException(
        status_code=HttpStatusCode.CONFLICT.value,
        detail="This connector's settings changed while it was loading. Try again.",
    )


def _raise_setup_failure(
    error: Exception, connector: BaseConnector, logger: logging.Logger, connector_id: str
) -> None:
    """Raise the answer for a connector that failed to start, or return when it has none (a bug)."""
    if isinstance(error, ConnectorInitError):
        message = str(error)  # user-written message
        answer = outage_status_for(error) or HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=message)
        _log_mapped_failure(logger, "connector.init_failed", error, answer, connector_id=connector_id)
        raise answer from error
    mapped = connection_failure(error, connector=connector.display_name)
    if mapped is not None:
        _log_mapped_failure(logger, "connector.init_failed", error, mapped, connector_id=connector_id)
        raise mapped from error


def _log_mapped_failure(
    logger: logging.Logger, event: str, error: BaseException, answer: HTTPException, **fields: object
) -> None:
    """The failure line for a mapped answer, classed as answered: a 403 the source marked as its rate limit is a 429."""
    rate_limited = answer.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value
    log_failure(logger, event, error, error_class="rate_limited" if rate_limited else None, **fields)


async def _build_and_store_connector(
    container: ConnectorAppContainer,
    connector_id: str,
    connector_type: str,
    connector_registry: ConnectorRegistry,
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
    *,
    is_admin: bool,
    logger: logging.Logger,
    for_file_read: bool = False,
) -> BaseConnector | None:
    """
    Ensure connector is initialized in container. If not, initialize it.

    Callers must hold ``connector_init_lock(connector_id)``; the existence check
    below is the re-check that makes the lock effective.

    Args:
        container: App container
        connector_id: Connector instance ID
        connector_type: Connector type (e.g., "ONEDRIVE", "SHAREPOINT ONLINE")
        connector_registry: Connector registry instance
        graph_provider: Graph DB provider
        user_id: User ID
        org_id: Organization ID
        is_admin: Whether user is admin
        logger: Logger instance
        for_file_read: The connector is loaded to serve a file, so it must still be on when it is kept. (Turning it on
            loads it while it is off.)

    Returns:
        BaseConnector instance if successful, None if Gmail/Drive (they use event-based init)

    Raises:
        HTTPException: If initialization fails
    """
    # Check if connector already exists in container
    connector_exists = (
        hasattr(container, 'connectors_map') and
        connector_id in container.connectors_map
    )

    if connector_exists:
        logger.info(f"Connector {connector_id} already initialized and stored in container")
        return container.connectors_map.get(connector_id)

    # Initialize connector
    logger.info(f"Initializing connector {connector_id} before use")
    sign_ins_before = sign_in_changes(connector_id)
    try:
        # Create data_store manually using already-resolved graph_provider to avoid coroutine reuse
        connector_type = connector_type.replace(" ", "").lower()

        # Fetch scope and createdBy from database App node
        connector_doc = await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value)
        if not connector_doc:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )
        scope = connector_doc.get(ConnectorRequestKeys.SCOPE, ConnectorScope.PERSONAL.value)
        created_by = connector_doc.get("createdBy", "")
        caller_org_id = org_id
        org_id = _org_of(connector_doc) or org_id
        connector_instance_name = connector_doc.get("name")
        config_service = resolve_config_service(container, org_id)
        data_store_provider = build_graph_data_store(logger, graph_provider, org_id)

        # Create connector using factory
        connector = await ConnectorFactory.create_connector(
            name=connector_type,
            logger=logger,
            data_store_provider=data_store_provider,
            config_service=config_service,
            connector_id=connector_id,
            scope=scope,
            created_by=created_by,
            org_id=org_id,
            data_entities_processor_cls=get_data_entities_processor_cls(),
            notification_service=container.connector_notification_service(),
            connector_instance_name=connector_instance_name,
        )

        if not connector:
            logger.error(f"Failed to create {connector_type} connector")
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail="Failed to create connector instance. Please check your configuration."
            )

        # Initialize connector
        logger.info(f"Calling init() for connector {connector_id}")
        try:
            is_initialized = await init_connector(connector)
        except Exception as init_error:
            # A half-initialised connector can own open clients (e.g. an HTTP session).
            with contextlib.suppress(Exception):
                await dispose_connector(connector)
            _raise_setup_failure(init_error, connector, logger, connector_id)
            raise

        if not is_initialized:
            error_msg = "Failed to initialize connector. Please check your credentials and configuration."
            # The connector logged why; a refused setup is the customer's to fix.
            logger.warning(f"{error_msg} connector_id={connector_id}")
            # Cleanup on failure
            with contextlib.suppress(Exception):
                await dispose_connector(connector)
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=error_msg
            )

        # Test connection
        logger.info(f"Testing connection for connector {connector_id}")
        try:
            connection_ok = await connector.test_connection_and_access()
            if not connection_ok:
                error_msg = "Connection test failed. Please verify your credentials have proper access."
                # The connector logged why; a refused setup is the customer's to fix.
                logger.warning(f"{error_msg} connector_id={connector_id}")
                # Cleanup on failure
                with contextlib.suppress(Exception):
                    await dispose_connector(connector)
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail=error_msg
                )
        except HTTPException:
            raise
        except Exception as test_error:
            # Cleanup on failure
            with contextlib.suppress(Exception):
                await dispose_connector(connector)
            _raise_setup_failure(test_error, connector, logger, connector_id)
            logger.error(
                "❌ Connection test failed for connector %s", connector_id, exc_info=True
            )
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail=action_failed("connect to this connector")
            ) from test_error

        logger.info(f"✅ Successfully initialized and tested {connector_type} connector")
        if not hasattr(container, 'connectors_map'):
            container.connectors_map = {}
        if is_custom_source(connector_doc):
            # There is no outside system whose connection this proved, so nothing is recorded: a reader who may not
            # change the source opens its stored content too.
            if for_file_read:
                try:      # what closed the source meanwhile found nothing in memory to drop
                    _refuse_file_read(await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value), caller_org_id)
                except BaseException:
                    with contextlib.suppress(Exception):
                        await dispose_connector(connector)
                    raise
            container.connectors_map[connector_id] = connector
            return connector
        # The connection test passed: any revoked credentials were replaced, so they no longer hide its records. Recorded
        # before the connector is kept: kept with the write failed, the next enable would reuse it and never clear the mark.
        updates: dict[str, Any] = {"isAuthenticated": True, CREDENTIALS_REVOKED_AT: None}
        if isinstance(connector.last_action_items, list):
            # The connection test found something for the admin before any sync has run.
            updates[ConnectorStateKeys.ACTION_ITEMS] = action_items_json(connector.last_action_items)

        async def refuse_changed() -> None:
            # What dropped the connector meanwhile found nothing in memory to drop.
            if for_file_read:
                _refuse_file_read(await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value), caller_org_id)
            if sign_in_changes(connector_id) != sign_ins_before:
                raise _changed_while_loading()

        revoked_at = connector_doc.get(CREDENTIALS_REVOKED_AT)
        # In the write's own statement: a revocation, or a switch-off, that came since the first read is not written over.
        conditions = [Cond(CREDENTIALS_REVOKED_AT, IS_NULL) if revoked_at is None else Cond(CREDENTIALS_REVOKED_AT, EQ, revoked_at)]
        if for_file_read:
            conditions.append(Cond("isActive", IS_TRUE))
        try:
            await refuse_changed()
            recorded = await connector_registry.update_connector_instance(
                connector_id=connector_id,
                updates=updates,
                # The connector's own state, so not judged by the rights of whoever needed it first: a reader who opens a
                # file, or the indexer, may not edit the connector.
                user_id=created_by,
                org_id=org_id,
                is_admin=True,
                raise_on_error=True,
                conditions=conditions,
                unset=(ConnectorStateKeys.SWITCH_OFF_NOTICE_PENDING_AT,),  # as the OAuth sign-in: no late notice of the old one
            )
            if not recorded:
                await refuse_changed()
                current = await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value)
                if current and current.get(CREDENTIALS_REVOKED_AT) != revoked_at:
                    raise _changed_while_loading()
                logger.error("connector.init.state_not_recorded connector_id=%s", connector_id)
                raise HTTPException(
                    status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                    detail=action_failed("connect to this connector"),
                )
            await notify_connector_permissions_changed(connector_id, org_id)  # the revoked time is cleared: the gate's input moved
            await refuse_changed()
        except BaseException:  # a cancelled request too: nothing else holds the connector yet
            with contextlib.suppress(Exception):
                await dispose_connector(connector)
            raise

        container.connectors_map[connector_id] = connector

        return connector

    except HTTPException:
        raise
    except Exception as e:
        logger.error("❌ Failed to initialize connector", exc_info=True)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("connect to this connector")
        ) from e


async def _mark_admin_off(
    connector_registry: ConnectorRegistry, connector_id: str, user_id: str, org_id: str, *, is_admin: bool,
) -> None:
    """Mark a connector that is already off as turned off by an admin, so a hide-when-off setting hides it. Only while it
    is still off, in the write's statement: another admin may have turned it on since the toggle read it."""
    if await connector_registry.update_connector_instance(
        connector_id=connector_id, updates={ADMIN_OFF_AT: get_epoch_timestamp_in_ms(), "updatedBy": user_id},
        user_id=user_id, org_id=org_id, is_admin=is_admin, raise_on_error=True, conditions=[Cond("isActive", NOT_TRUE)],
    ):
        await notify_connector_permissions_changed(connector_id, org_id)


_OFF_MARKERS = (ADMIN_OFF_AT, CONFIG_SAVE_OFF_AT)


def _has_off_marker(stored: dict[str, Any]) -> bool:
    return any(stored.get(marker) is not None for marker in _OFF_MARKERS)


async def _clear_off_markers(
    connector_registry: ConnectorRegistry, connector_id: str, user_id: str, org_id: str, *, is_admin: bool,
    conditions: list[Cond],
) -> None:
    """Serve an on connector's records again: clear the off markers, only while ``conditions`` hold (the caller's on is still
    the connector's state), then drop the caches keyed on it. Raises a store failure: the records stay hidden, which the
    caller answers."""
    if await connector_registry.update_connector_instance(
        connector_id=connector_id, updates=dict.fromkeys(_OFF_MARKERS), user_id=user_id, org_id=org_id,
        is_admin=is_admin, raise_on_error=True, conditions=conditions,
    ):
        await notify_connector_permissions_changed(connector_id, org_id)


async def _clear_off_markers_of_a_handed_off_on(
    connector_registry: ConnectorRegistry, connector_id: str, stored: dict[str, Any], user_id: str, org_id: str, *,
    is_admin: bool,
) -> None:
    """A turn-on of a connector already on, with an off marker left: the retry after an on whose appEnabled was published
    but whose clear failed. Clears only when that handoff was recorded for the connector's last toggle, in the write's own
    statement: an on whose publish is still out has not recorded it, and clearing then would show the records of a
    connector its failed publish turns back off, and stamp a write its revert no longer matches. Not refused by the lock:
    the sync that on started holds it, and clearing the markers changes nothing it reads."""
    if not _handed_off(stored):
        return
    seq = stored[ConnectorStateKeys.TOGGLE_SEQ]
    await _clear_off_markers(
        connector_registry, connector_id, user_id, org_id, is_admin=is_admin, conditions=[
            Cond(ConnectorStateKeys.TOGGLE_SEQ, EQ, seq), Cond(ConnectorStateKeys.HANDED_OFF_SEQ, EQ, seq), Cond("isActive", IS_TRUE),
        ],
    )


# The toggle's permission exactly (scope and role): whoever may turn the connector off decides what that off hides.
@router.put("/api/v1/connectors/{connector_id}/records-when-off", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_SYNC)), Depends(keep_connector_inside_connection), Depends(require_connector_not_locked)])
async def update_connector_records_when_off(
    connector_id: str,
    request: Request,
) -> dict[str, Any]:
    """Set what a connector's records do while it is off: ``keep`` (still served, with the access they had) or ``hide``.

    Who may toggle the connector may set this. The change reaches the connector gate at the next read; caches keyed on
    the connector are dropped with it.
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry
    user_context = _get_user_context(request)
    org_id = current_org_id()
    try:
        body = await read_json_object(request)
        value = body.get(RECORDS_WHEN_OFF)
        if value not in RECORDS_WHEN_OFF_VALUES:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Choose whether this connector's records stay searchable or are hidden while it is off.",
            )
        instance = await _get_and_validate_connector_instance(connector_id, user_context, connector_registry, logger)
        await check_beta_connector_access(instance.get("type", ""), request)
        _validate_connector_permissions(instance, user_context["user_id"], is_admin=user_context["is_admin"], action="update")
        updated = await connector_registry.update_connector_instance(
            connector_id=connector_id,
            updates={RECORDS_WHEN_OFF: value, "updatedBy": user_context["user_id"]},
            user_id=user_context["user_id"],
            org_id=org_id,
            is_admin=user_context["is_admin"],
            raise_on_error=True,
        )
        if not updated:
            logger.info("connector.update.not_found connector_id=%s op=records_when_off", connector_id)
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This connector"))
        await notify_connector_permissions_changed(connector_id, org_id)
        return {"success": True, "connector": {"_key": connector_id, RECORDS_WHEN_OFF: records_when_off(updated)}}
    except HTTPException:
        raise
    except Exception as e:
        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="records_when_off", connector_id=connector_id)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("change what this connector's records do while it is off"),
        ) from e


# ============================================================================
# Connector Toggle Endpoint
# ============================================================================

@router.post("/api/v1/connectors/{connector_id}/toggle", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_SYNC)), Depends(keep_connector_inside_connection)])
async def toggle_connector_instance(
    connector_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider)
) -> dict[str, Any]:
    """
    Toggle connector instance active status and trigger sync events.

    Args:
        connector_id: Unique instance key
        request: FastAPI request object
        graph_provider: Injected graph DB provider

    Returns:
        Dictionary with success status

    Raises:
        HTTPException: 400 for validation errors, 404 if instance not found
    """
    container = request.app.container
    logger = container.logger()
    producer = container.messaging_producer
    connector_registry = request.app.state.connector_registry

    user_info = {
        "orgId": request.state.user.get("orgId"),
        "userId": request.state.user.get("userId")
    }


    # Read by the catch-all's log line, which an error before the body is read also reaches.
    toggle_type = None
    try:
        body = await read_json_object(request)
        toggle_type = body.get("type")
        full_sync = body.get("fullSync", False)
        # A temporary off before a configuration save: it hides the records only once CONFIG_SAVE_GRACE_MS has passed.
        for_config_save = body.get("forConfigSave") is True
        if not toggle_type or toggle_type not in ["sync", "agent"]:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Choose whether to turn syncing or the agent on or off, then try again."
            )
        # The state the caller wants. A request that names it can be sent twice
        # with the same result; one that does not flips the current state, which
        # a retried request undoes.
        # Only an absent key flips: an explicit null is a malformed request, not an old client.
        requested_enabled = body.get("enabled")
        if "enabled" in body and not isinstance(requested_enabled, bool):
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Choose whether to turn syncing or the agent on or off, then try again."
            )

        logger.info(f"Toggling connector instance {connector_id} {toggle_type} status")


        # Get organization
        org = await get_org_or_503(graph_provider, user_info["orgId"])
        if not org:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="Organization not found"
            )
        org_id = user_info["orgId"]
        user_id = user_info["userId"]
        is_admin = is_request_admin(request)
        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )

        # Get instance
        instance = await connector_registry.get_connector_instance(connector_id=connector_id,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin
        )
        if not instance:
            logger.info(f"Connector instance {connector_id} not found or access denied")
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )

        current_sync_status = instance["isActive"]
        current_agent_status = instance.get("isAgentActive", False)
        connector_type = instance.get("type", "").upper()

        await check_beta_connector_access(connector_type, request)

        if instance.get("scope") == ConnectorScope.TEAM.value and not is_admin:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only administrators can toggle team connectors"
            )
        if instance.get("createdBy") != user_id and not is_admin:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only the creator or an administrator can toggle this connector"
            )
        if instance.get("scope") == ConnectorScope.PERSONAL.value and instance.get("createdBy") != user_id:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="Only the creator can toggle this connector"
            )

        if full_sync:
            _refuse_sync_of_a_push_source(instance)
        # Before the no-change answer too: a connector being deleted is never reported as on or off.
        _check_connector_not_deleting(instance)
        # The instance above is the API's view of the connector, which leaves out the admin-off marker: read as stored, so the
        # no-change answer sees a marker already there and a revert puts back the value it replaced, never a missing one.
        stored = await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value)
        if not stored:
            logger.info("connector.update.not_found connector_id=%s op=toggle", connector_id)
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This connector"))

        # Determine target status
        if toggle_type == "sync":
            current_status = bool(current_sync_status)
            status_field = "isActive"
        else:  # agent
            current_status = bool(current_agent_status)
            status_field = "isAgentActive"
        if requested_enabled is None:
            logger.warning(
                f"Toggle of connector instance {connector_id} {toggle_type} sent no 'enabled'; "
                "flipping the current state"
            )
            target_status = not current_status
        else:
            target_status = requested_enabled

        if target_status == current_status:
            if toggle_type == "sync" and not target_status and not for_config_save and stored.get(ADMIN_OFF_AT) is None:
                # Off already (a configuration save, revoked credentials) and now turned off by an admin: the off is theirs.
                # A write, so a running sync's lock refuses it as it refuses any change; a retry that writes nothing is not.
                _check_connector_not_locked(instance)
                await _mark_admin_off(connector_registry, connector_id, user_id, org_id, is_admin=is_admin)
            if toggle_type == "sync" and target_status and _has_off_marker(stored):
                await _clear_off_markers_of_a_handed_off_on(connector_registry, connector_id, stored, user_id, org_id, is_admin=is_admin)
            # Already in the requested state, e.g. a retry of a request that landed:
            # no write, no event, so no second sync or cleanup.
            logger.info(
                f"Connector instance {connector_id} {toggle_type} is already "
                f"{'on' if target_status else 'off'}; nothing to change"
            )
            return {
                "success": True,
                "enabled": target_status,
                "changed": False,
                "message": f"Connector instance {connector_id} {toggle_type} was already "
                f"{'enabled' if target_status else 'disabled'}",
            }
        if toggle_type == "sync" and target_status and stored.get(CREDENTIALS_REVOKED_AT) is not None \
                and stored.get(ConnectorStateKeys.IS_AUTHENTICATED) is False:
            # Switched off because the source stopped accepting its sign-in: only a new sign-in clears that (and the mark), so
            # turning it on without one would run a sync on a revoked credential. Read as stored, before any cached instance.
            logger.info("connector.update.refused connector_id=%s op=toggle reason=sign_in_revoked", connector_id)
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value, detail="Sign in again to turn this connector back on.",
            )
        # Checked here rather than as a route dependency, so a retried request that
        # changes nothing still succeeds while a sync it started holds the lock.
        _check_connector_not_locked(instance)

        owner_updates: dict[str, Any] = {}
        # Validate prerequisites when enabling
        if toggle_type == "sync" and not current_sync_status:
            auth_type = (instance.get("authType") or "").upper()
            config_service = resolve_config_service(container, org_id)
            config_path = _get_config_path_for_instance(connector_id)
            config = await await_or_503(read_oauth_config(config_service, config_path))

            org_account_type = str(org.get("accountType", "")).lower()
            custom_google_business_logic = (
                org_account_type == "enterprise" and
                connector_type in ["GMAIL", "GMAIL WORKSPACE", "DRIVE", "DRIVE WORKSPACE", "GCS"] and
                instance.get("scope") == ConnectorScope.TEAM.value
            )

            if auth_type == AuthType.OAUTH:
                if custom_google_business_logic:
                    auth_creds = config.get(OAuthConfigKeys.AUTH, {}) if config else {}
                    if not auth_creds or not (
                        auth_creds.get(AuthFieldKeys.CLIENT_ID_ALT) and
                        auth_creds.get("adminEmail")
                    ):
                        raise HTTPException(
                            status_code=HttpStatusCode.BAD_REQUEST.value,
                            detail="Connector cannot be enabled until OAuth authentication is completed"
                        )
                else:
                    creds = (config or {}).get(OAuthConfigKeys.CREDENTIALS) if config else None
                    if not creds or not creds.get(OAuthConfigKeys.ACCESS_TOKEN):
                        raise HTTPException(
                            status_code=HttpStatusCode.BAD_REQUEST.value,
                            detail="Connector cannot be enabled until OAuth authentication is completed"
                        )
            else:
                if not instance.get("isConfigured", False):
                    raise HTTPException(
                        status_code=HttpStatusCode.BAD_REQUEST.value,
                        detail="Connector must be configured before enabling"
                    )

            await _validate_sync_filter_selections(
                connector_registry, instance.get("type", ""), config or {}, "enabling this connector"
            )

            # add owner fields to the instance if local fs connector
            if _is_local_fs_connector_type(connector_type):
                owner_updates = _local_fs_owner_claim(connector_id, instance, body)

            # Initialize connector when enabling (if not already initialized)
            try:
                await _ensure_connector_initialized(
                    container=container,
                    connector_id=connector_id,
                    connector_type=connector_type,
                    connector_registry=connector_registry,
                    graph_provider=graph_provider,
                    user_id=user_id,
                    org_id=org_id,
                    is_admin=is_admin,
                    logger=logger
                )
            except HTTPException as e:
                if e.status_code != HttpStatusCode.BAD_GATEWAY.value:
                    raise
                # The source did not answer, most often because its address is wrong. A 502 would read
                # as a fault of ours: its words are replaced on the way to the person who typed it.
                detail = e.detail if isinstance(e.__cause__, ConnectorInitError) else (
                    f"Could not reach {instance.get('type') or 'the source'}. Check the address in the connector's "
                    "settings and that the server is running, then try again."
                )
                raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=detail) from e

        if toggle_type == "agent" and not current_agent_status:
            # Check if connector supports agent functionality
            if not instance.get("supportsAgent", False):
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail="This connector does not support agent functionality"
                )

            if not instance.get("isConfigured", False):
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail="Connector must be configured before enabling"
                )

        # Update connector status
        now = get_epoch_timestamp_in_ms()
        updates = {
            status_field: target_status,
            "updatedAtTimestamp": now,
            "updatedBy": user_id,
            **owner_updates,
        }
        if toggle_type == "sync" and not target_status:
            # The off marker the gate reads: an admin's off hides at once, a configuration save's after CONFIG_SAVE_GRACE_MS.
            # Restored by a revert. A turn on clears the markers only once its appEnabled is published (below).
            owner_updates = {**owner_updates, CONFIG_SAVE_OFF_AT if for_config_save else ADMIN_OFF_AT: now}
        updates.update(owner_updates)
        if toggle_type == "sync" and target_status:
            # The stranded-record sweep waits this long past it before sending
            # records parked while the connector was off, so it does not send
            # them beside the appEnabled re-queue. updatedAtTimestamp would do
            # too, but every app write moves it.
            updates["enabledAtTimestamp"] = now

        toggle_seq: int | None = None
        if toggle_type == "sync":
            # The appDisabled/appEnabled events are handled after this returns, and a quick
            # off-then-on can see the off's event handled after the on was written. Each
            # sync toggle numbers itself, in the same transaction as the flip, so the
            # handler can tell a superseded event from a current one.
            txn = await graph_provider.begin_transaction(
                read=[CollectionNames.APPS.value], write=[CollectionNames.APPS.value], explicit=True,
            )
            try:
                toggle_seq = await graph_provider.increment_node_field(
                    connector_id, CollectionNames.APPS.value, ConnectorStateKeys.TOGGLE_SEQ, transaction=txn,
                )
                success = await connector_registry.update_connector_instance(
                    connector_id=connector_id,
                    updates=updates,
                    user_id=user_id,
                    org_id=org_id,
                    is_admin=is_admin,
                    transaction=txn,
                    raise_on_error=True,
                )
                if not success:
                    await graph_provider.rollback_transaction(txn)
                else:
                    await graph_provider.commit_transaction(txn)
            except BaseException:
                await graph_provider.rollback_transaction(txn)
                raise
        else:
            success = await connector_registry.update_connector_instance(
                connector_id=connector_id,
                updates=updates,
                user_id=user_id,
                org_id=org_id,
                is_admin=is_admin,
                raise_on_error=True,
            )
        if not success:
            logger.info("connector.update.not_found connector_id=%s op=toggle", connector_id)
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )

        logger.info(f"Successfully toggled connector instance {connector_id} {toggle_type} to {target_status}")
        if any(marker in owner_updates for marker in _OFF_MARKERS):
            await notify_connector_permissions_changed(connector_id, org_id)

        if toggle_type == "sync":
            # Prepare event messaging
            event_type = "appEnabled" if target_status else "appDisabled"
            credentials_route = f"api/v1/configurationManager/internal/connectors/{connector_id}/config"

            payload = {
                "orgId": user_info["orgId"],
                "appGroup": instance["appGroup"],
                "appGroupId": instance.get("appGroupId"),
                "credentialsRoute": credentials_route,
                "apps": [connector_type.replace(" ", "").lower()],
                "connectorId": connector_id,
                "syncAction": "immediate",
                "scope": instance.get("scope"),
                "fullSync": full_sync,
                "syncedBy": user_info.get("userId", ""),
            }
            if toggle_seq is not None:
                payload[ConnectorStateKeys.TOGGLE_SEQ] = toggle_seq

            message = {
                "eventType": event_type,
                "payload": payload,
                "timestamp": get_epoch_timestamp_in_ms()
            }


            try:
                await producer.send_message(topic="entity-events", message=message)
            except Exception:
                # The flip is already committed; without this the connector reads as
                # enabled with no appEnabled event and no schedule behind it.
                reverted = await _revert_toggle(
                    graph_provider,
                    connector_id,
                    stored,
                    status_field,
                    owner_updates,
                    previous=not target_status,
                    written_at=success.get("updatedAtTimestamp") if isinstance(success, dict) else None,
                    logger=logger,
                    toggle_seq=toggle_seq,
                )
                if reverted and any(marker in owner_updates for marker in _OFF_MARKERS):
                    await notify_connector_permissions_changed(connector_id, org_id)  # the marker is back as it was
                if reverted and target_status:
                    await evict_cached_connector(container, connector_id, logger)
                    if toggle_seq is not None:
                        # An off handled while this on stood was skipped as superseded; the
                        # connector is off again, so its sync stop and cleanup are still owed.
                        await _send_revert_disabled(producer, message, toggle_seq + 1, logger)
                raise

            # Drop the instance now so a quick re-enable rebuilds it with init(); its
            # cleanup waits for a sync still running here, which appDisabled stops.
            if not target_status:
                await evict_cached_connector(container, connector_id, logger)
            else:
                # The handoff is published, so the records come back now and not before: a failed publish above left them
                # hidden. Every on clears, not only one that read a marker: an off may have marked the connector while this
                # on waited to start it. Only while this on is the connector's last toggle, so a later off's marker is never
                # cleared.
                kept_on = [Cond("isActive", IS_TRUE)]
                handoff_recorded = True
                if toggle_seq is not None:
                    kept_on.insert(0, Cond(ConnectorStateKeys.TOGGLE_SEQ, EQ, toggle_seq))
                    try:
                        # Recorded first, so a retried on can tell this finished handoff from one still being published.
                        await connector_registry.update_connector_instance(
                            connector_id=connector_id, updates={ConnectorStateKeys.HANDED_OFF_SEQ: toggle_seq}, user_id=user_id,
                            org_id=org_id, is_admin=is_admin, raise_on_error=True, conditions=kept_on,
                        )
                    except Exception as e:
                        # Only a later retry needs the record; this request knows its handoff went out, so it still clears.
                        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="toggle_handoff", connector_id=connector_id)
                        handoff_recorded = False
                try:
                    await _clear_off_markers(
                        connector_registry, connector_id, user_id, org_id, is_admin=is_admin, conditions=kept_on,
                    )
                except Exception as e:
                    log_failure(logger, "connector.route.failed", e, include_error_text=False, op="toggle_unhide", connector_id=connector_id)
                    if handoff_recorded:
                        raise HTTPException(
                            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                            detail="The connector is on, but its records are still hidden. Turn it on again to show them.",
                        ) from e
                    error = HTTPException(
                        status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                        detail="The connector is on, but its records are still hidden. Turn it off and on again to show them.",
                    )
                    error.retry_safe = False  # type: ignore[attr-defined]  # a retried on cannot clear them: it stays a 500
                    raise error from e

        await tell_owner_of_toggle(
            container, instance, connector_id=connector_id, actor_id=user_id, org_id=bound_org_id(),
            toggle_type=toggle_type, enabled=target_status,
        )

        return {
            "success": True,
            "enabled": target_status,
            "changed": True,
            "message": f"Connector instance {connector_id} {toggle_type} toggled successfully"
        }

    except HTTPException:
        raise
    except Exception as e:
        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="toggle", connector_id=connector_id, toggle_type=toggle_type)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("turn this connector on or off")
        ) from e


# The gateway shows these two as they are only because its reader-friendly.ts lists them.
CONNECTOR_BUSY = "This connector is busy right now, so it was not removed. Please try again in a moment."
# 35 minutes: the storage-release loop clears a mark after GRACE_MS, SEARCH_SECONDS and one TICK_SECONDS at the latest.
CONNECTOR_LEFT_MARKED = "This connector was not removed. It can show as being removed for up to 35 minutes; after that, please try again."


async def _limit_delete_statements() -> None:
    """Route dependency, first in the list: no graph statement of a delete request keeps the person waiting longer than this."""
    limit_statements_from_here(REQUEST_WAIT_SECONDS)


@router.delete("/api/v1/connectors/{connector_id}", dependencies=[Depends(_limit_delete_statements), Depends(require_scopes(OAuthScopes.CONNECTOR_DELETE)), Depends(keep_connector_inside_connection), Depends(require_connector_not_locked)])
async def delete_connector_instance(
    connector_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> JSONResponse:
    """
    Initiate async deletion of a connector instance.

    Marks the connector as DELETING, sends an appDisabled event to stop
    active sync, then publishes a connectorType.delete event to the
    sync-events Kafka topic and returns 202 immediately.  The actual
    graph-DB deletion and Qdrant cleanup run in the sync consumer.

    Returns 409 if a deletion is already in progress for this connector.
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry

    try:
        # 1. Validate user context
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        is_admin = is_request_admin(request)

        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )

        # 2. Fetch and validate connector instance under the *deletion* gate:
        # the read gate 404s an admin on another user's personal connector,
        # which would make the admin allowance below unreachable.
        instance = await connector_registry.get_connector_instance_for_deletion(
            connector_id=connector_id,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin
        )

        if not instance:
            logger.info(f"Connector instance {connector_id} not found or access denied")
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=not_found("This connector")
            )

        connector_type = instance.get("type", "")

        # Check beta connector access
        await check_beta_connector_access(connector_type, request)

        # 3. Permission check — only creator or admin can delete
        _validate_connector_deletion_permissions(instance, user_id, is_admin=is_admin, logger=logger)

        # 4. Guard against duplicate deletion requests
        if instance.get("status") == "DELETING":
            raise HTTPException(
                status_code=HttpStatusCode.CONFLICT.value,
                detail="Connector deletion is already in progress"
            )

        # 4a. Block deletion if any active agent has this connector as a knowledge source and its keeper can use it.
        # Must run BEFORE the Kafka events below — once those publish, the deletion is
        # effectively committed. Fail-closed: if the check itself errors, block deletion.
        changed_just_now = "Cannot delete connector: the agents that use it, or who can open it, changed just now. Please try again."
        uses: object = None
        try:
            agents = await graph_provider.check_connector_in_use(connector_id)
            if not isinstance(agents, list):
                logger.error(
                    f"check_connector_in_use returned unexpected type: {type(agents)} "
                    f"for connector {connector_id}"
                )
                raise HTTPException(
                    status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                    detail="Cannot delete connector: Invalid response from agent usage check. Please try again or contact support."
                )
            if agents:
                # Here, not at the top: it loads the agent stack, which only this case needs.
                from app.modules.agents.knowledge_scope import (
                    ConnectorChangedError,
                    agents_that_can_use,
                    connector_uses,
                    hides_who_can_use,
                )

                uses = await connector_uses(graph_provider, connector_id, agents)
                try:
                    agents = await agents_that_can_use(graph_provider, connector_id, agents, org_id)
                except ConnectorChangedError:
                    raise HTTPException(status_code=HttpStatusCode.CONFLICT.value, detail=changed_just_now) from None
            if agents:
                agent_names = await _agent_names_open_to(graph_provider, agents, user_id, org_id)
                connector_name = instance.get("name") or instance.get("type") or connector_id
                detail = _format_connector_in_use_detail(connector_name, agent_names, len(agents) - len(agent_names))
                app = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
                if app and hides_who_can_use(app):
                    detail += (
                        " The connector is turned off or signed out, so agents that can't use it count too. "
                        "To leave those out, turn it on or sign in again, then try again."
                    )
                logger.warning(
                    f"⚠️ Blocking deletion of connector {connector_id}: "
                    f"found {len(agents)} agent(s) using it"
                )
                raise HTTPException(
                    status_code=HttpStatusCode.CONFLICT.value,
                    detail=detail,
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(
                f"Failed to check agent usage for connector {connector_id}: {e}",
                exc_info=True,
            )
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail="Cannot delete connector: Unable to verify if it's in use by agents. Please try again or contact support."
            ) from e

        async def refuse_if_uses_changed() -> None:
            """An agent was given the connector, or a person access to it, since the check in 4a."""
            naming = await graph_provider.check_connector_in_use(connector_id)
            uses_now: object = None
            if naming:
                from app.modules.agents.knowledge_scope import connector_uses

                uses_now = await connector_uses(graph_provider, connector_id, naming)
            if uses_now != uses:
                raise HTTPException(
                    status_code=HttpStatusCode.CONFLICT.value,
                    detail=changed_just_now,
                )

        logger.info(f"🗑️ Initiating async deletion of connector {connector_id} by user {user_id}")

        # 5-7. Mark it DELETING, stop its sync and publish the deletion event (consumed by the sync consumer). The
        # check in step 4 read an earlier status; the mark is conditional, so of concurrent requests one starts it.
        audience = await removal_audience(graph_provider, instance, connector_id, actor_id=user_id)
        under_way = await request_connector_delete(
            graph_provider, container.messaging_producer, org_id, connector_id, instance,
            config_service=container.config_service(), actor=user_id, logger=logger, recheck=refuse_if_uses_changed,
        )
        if under_way is False:
            raise HTTPException(
                status_code=HttpStatusCode.CONFLICT.value,
                detail="Connector deletion is already in progress"
            )
        # None: nobody can say yet whether it will be deleted. If it is, the delete run tells the same people.
        if under_way:
            platform_events.emit(
                "connector.removed",
                org_id=org_id,
                user_id=user_id,
                email_domain=domain_from_email(request.state.user.get("email")),
                connector=connector_type,
                connector_id=connector_id,
                request_id=current_request_id(),
            )

            await tell_of_removal(container, instance, audience, org_id=org_id, connector_id=connector_id)

        return JSONResponse(
            status_code=202,
            content={
                "success": True,
                "message": "Connector deletion initiated",
                "connectorId": connector_id,
                "status": "DELETING",
            },
        )

    except HTTPException:
        raise
    except ConnectorBusyError as e:
        log_failure(logger, "connector_delete.connector_busy", e, level=logging.WARNING, include_error_text=False,
                    org_id=org_id, connector_id=connector_id)
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value,
            detail=CONNECTOR_BUSY,
            headers={"Retry-After": "30"},
        ) from e
    except ConnectorLeftMarkedError as e:
        log_failure(logger, "connector_delete.left_marked", e, level=logging.WARNING, include_error_text=False,
                    org_id=org_id, connector_id=connector_id)
        if isinstance(e.__cause__, HTTPException):
            raise e.__cause__ from None  # refused: why it was matters more
        raise HTTPException(status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=CONNECTOR_LEFT_MARKED) from e
    except Exception as e:
        logger.error(f"❌ Failed to initiate deletion for connector {connector_id}: {e}", exc_info=True)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to initiate connector deletion. Please try again."
        ) from e


@router.get("/api/v1/connectors/{connector_id}/deletion", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ)), Depends(keep_connector_inside_connection)])
async def get_connector_deletion_status(
    connector_id: str,
    request: Request,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> JSONResponse:
    """How far the removal of a connector has got, for whoever may remove it (an admin or its creator, the gate of
    the delete). 404 once the connector is gone. ``startedAt``, ``recordsLeft`` and ``retry`` are set only while it is
    DELETING: a status that left DELETING with the connector still there means the delete failed and was put back."""
    container = request.app.container
    user_id = request.state.user.get("userId")
    org_id = bound_org_id()
    if not user_id or not org_id:
        raise HTTPException(status_code=HttpStatusCode.UNAUTHORIZED.value, detail="User not authenticated")
    is_admin = is_request_admin(request)
    instance = await request.app.state.connector_registry.get_connector_instance_for_deletion(
        connector_id=connector_id, user_id=user_id, org_id=org_id, is_admin=is_admin,
    )
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This connector"))
    _validate_connector_deletion_permissions(instance, user_id, is_admin=is_admin, logger=container.logger())
    body: dict[str, Any] = {
        "connectorId": connector_id, "status": instance.get("status"), "startedAt": None, "recordsLeft": None, "retry": None,
    }
    if instance.get("status") == "DELETING":
        # A store that cannot answer is a 503: an unread intent is not "no retry".
        intent = await await_or_503(read_pending_storage_release(container.config_service(), org_id, connector_id)) or {}
        # The delete's request records the intent right after the DELETING mark; without one, the mark's time.
        body["startedAt"] = intent.get("requestedAt") or instance.get("updatedAtTimestamp")
        body["recordsLeft"] = await await_or_503(graph_provider.count_nodes_by_filters(
            CollectionNames.RECORDS.value, filters={"connectorId": connector_id, "orgId": org_id},
        ))
        if intent.get("attempts"):
            body["retry"] = {"attempts": int(intent["attempts"]), "nextAttemptAt": intent.get("nextAttemptAt")}
    return JSONResponse(content=body)


# ============================================================================
# Schema Endpoint
# ============================================================================

def _clean_schema_for_response(schema: dict[str, Any]) -> dict[str, Any]:
    """
    Clean schema response by removing internal/redundant fields.

    Removes:
    - _oauth_configs: Internal OAuth config storage (not needed in schema)
    - Top-level OAuth fields in auth (authorizeUrl, tokenUrl, scopes, oauthConfigs)
      These are redundant - OAuth configs are fetched separately from OAuth config registry
      when needed (using oauth_config_id stored in etcd)

    Keeps:
    - redirectUri and displayRedirectUri in auth type's schema (needed for form display)
    - All schema fields and structure needed for form rendering
    - supportedAuthTypes (needed for auth type selection)

    Args:
        schema: Raw schema from metadata

    Returns:
        Cleaned schema without redundant fields
    """
    import copy
    cleaned = copy.deepcopy(schema)

    # Remove internal OAuth configs storage
    cleaned.pop("_oauth_configs", None)

    # Clean auth section
    if OAuthConfigKeys.AUTH in cleaned:
        auth = cleaned[OAuthConfigKeys.AUTH]

        # Remove top-level OAuth fields (these are redundant)
        # OAuth configs are fetched from OAuth config registry when needed
        # using the oauth_config_id stored in etcd
        auth.pop(AuthFieldKeys.AUTHORIZE_URL, None)
        auth.pop(AuthFieldKeys.TOKEN_URL, None)
        auth.pop("scopes", None)
        auth.pop("oauthConfigs", None)

        # Keep redirectUri and displayRedirectUri at top level for backward compatibility
        # but they should primarily come from the auth type's schema
        # The auth type's schema is the source of truth for redirectUri

    return cleaned


@router.get("/api/v1/connectors/registry/{connector_type}/schema", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
async def get_connector_schema(
    connector_type: str,
    request: Request
) -> dict[str, Any]:
    """
    Get connector schema from registry.

    Args:
        connector_type: Type of connector
        request: FastAPI request object

    Returns:
        Dictionary with connector schema (cleaned of redundant fields)

    Raises:
        HTTPException: 404 if connector type not found
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry
    logger.info("Getting connector schema")
    try:
        await check_beta_connector_access(connector_type, request)
        metadata = await connector_registry.get_connector_metadata(connector_type)
        if not metadata:
            logger.warning("Connector type not found")
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="Connector type not found"
            )

        raw_schema = metadata.get(ConnectorRequestKeys.CONFIG, {})
        cleaned_schema = _clean_schema_for_response(raw_schema)

        # Promoted fields are stripped from the config blob in _build_connector_info.
        # Re-inject them so the schema endpoint exposes the full connector metadata.
        for promoted_key in (
            'documentationLinks',
            'isAdminAccessRequired',
            'personalConnectorType',
        ):
            if promoted_key in metadata:
                cleaned_schema[promoted_key] = metadata[promoted_key]

        cleaned_schema["supportsConnectionCheck"] = _connection_check_class(connector_type) is not None

        return {
            "success": True,
            "schema": cleaned_schema
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting schema for {connector_type}: {e}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load this connector's setup form")
        ) from e


def _auth_section(config: object) -> dict[str, Any]:
    """The auth settings in a connector config; {} when there are none."""
    auth = cast(dict[str, Any], config).get(OAuthConfigKeys.AUTH) if isinstance(config, dict) else None
    return cast(dict[str, Any], auth) if isinstance(auth, dict) else {}


def _auth_save_problem(
    connector_type: str, auth: object, stored_auth: dict[str, Any] | None, auth_type: object = None,
    *, scope: object = None,
) -> str | None:
    """What the connector has against saving ``auth`` over ``stored_auth`` (None while creating).

    ``auth_type`` is the instance's own, which an update cannot change: a request's ``authType`` must
    not pick which checks the settings get.
    """
    if not isinstance(auth, dict):
        return None
    connector_cls = ConnectorFactory.get_connector_class(connector_type.replace(" ", ""))
    if connector_cls is None:
        return None
    merged = {**(stored_auth or {}), **cast(dict[str, Any], auth)}
    if isinstance(auth_type, str) and auth_type.strip():
        merged["authType"] = auth_type
    return connector_cls.auth_save_problem(merged, stored_auth, public_only=public_only_for_scope(scope))


async def _store_config_action_items(
    request: Request, connector_type: str, connector_id: str, auth: object, logger: logging.Logger
) -> None:
    """Refresh what the admin has to do about these saved auth settings, which the instance card shows.

    Right after the save, so fixing the settings clears the card without waiting for a sync.
    Never fails the save: a stale item is corrected by the next sync."""
    if not isinstance(auth, dict):
        return
    connector_cls = ConnectorFactory.get_connector_class(connector_type.replace(" ", ""))
    items = connector_cls.config_action_items(cast(dict[str, Any], auth)) if connector_cls is not None else None
    if items is None:
        return
    try:
        await request.app.state.graph_provider.update_node(
            connector_id,
            CollectionNames.APPS.value,
            {ConnectorStateKeys.ACTION_ITEMS: action_items_json(items)},
        )
    except Exception as e:
        logger.warning("Could not refresh the action items of connector %s: %s", connector_id, e)


def _reject_auth_the_connector_refuses(
    connector_type: str, auth: object, stored_auth: dict[str, Any] | None, auth_type: object = None,
    *, scope: object = None,
) -> None:
    problem = _auth_save_problem(connector_type, auth, stored_auth, auth_type, scope=scope)
    if problem:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=problem)


def _connection_check_class(connector_type: str) -> type[BaseConnector] | None:
    connector_cls = ConnectorFactory.get_connector_class(connector_type.replace(" ", ""))
    if connector_cls is None or not connector_cls.supports_connection_check():
        return None
    return connector_cls


@router.post(
    "/api/v1/connectors/registry/{connector_type}/test-connection",
    dependencies=[Depends(require_interactive_session_except(_CONNECTOR_TEST_ALLOWED, _EMPTY_AUTH_OK)), Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE))],
)
async def check_connector_connection(connector_type: str, request: Request) -> dict[str, Any]:
    """Try the auth settings on the setup form before they are saved.

    With ``connectorId`` (editing an instance) the settings are laid over the saved ones,
    as saving them does, so the check sees what the save will store: a secret sent back
    as the mask keeps the saved value. A failed check is a
    200 with ``success: false``; its ``message`` is meant for the user.
    """
    container = request.app.container
    logger = container.logger()
    connector_registry = request.app.state.connector_registry

    user_id = request.state.user.get("userId")
    org_id = request.state.user.get("orgId")
    if not user_id or not org_id:
        raise HTTPException(
            status_code=HttpStatusCode.UNAUTHORIZED.value,
            detail="User not authenticated"
        )

    await check_beta_connector_access(connector_type, request)
    type_metadata = await connector_registry.get_connector_metadata(connector_type)
    if not type_metadata:
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value,
            detail="Connector type not found in registry"
        )
    is_admin = is_request_admin(request)
    # Creating a connector takes the same rule: a member makes personal ones, so a type
    # without personal scope is not theirs to try.
    supported_scopes = type_metadata.get("scope", [ConnectorScope.PERSONAL])
    if not is_admin and ConnectorScope.PERSONAL.value not in supported_scopes:
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail=f"Only administrators can set up {connector_type} connectors"
        )
    connector_cls = _connection_check_class(connector_type)
    if connector_cls is None:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"{connector_type} has no connection check"
        )

    body = _trim_connector_config(await read_json_object(request))
    auth = body.get(OAuthConfigKeys.AUTH)
    if not isinstance(auth, dict):
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="auth must be an object"
        )
    # The form holds only the chosen type's fields; which type was chosen comes beside them.
    auth_type = body.get("authType")
    if isinstance(auth_type, str) and auth_type and "authType" not in auth:
        auth = {**auth, "authType": auth_type}
    secret_auth_fields = await _secret_auth_field_names(connector_registry, connector_type)
    auth = _without_masked_secrets(_without_server_set_auth_fields(auth), secret_auth_fields)

    connector_id = body.get("connectorId")
    stored_auth: dict[str, Any] | None = None
    # The address rule is the scope's: an admin sets up team connectors, a member personal ones.
    scope = ConnectorScope.TEAM.value if is_admin else ConnectorScope.PERSONAL.value
    if connector_id:
        await keep_connector_inside_connection(connector_id, request)
        instance = await get_validated_connector_instance(connector_id, request)
        if instance.get("type", "").replace(" ", "").lower() != connector_type.replace(" ", "").lower():
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="connectorId is not a connector of this type"
            )
        # An instance keeps its own scope: a member's personal connector stays personal.
        scope = instance.get("scope") or ConnectorScope.PERSONAL.value
        config_service = resolve_config_service(container, org_id)
        saved = await await_or_503(read_oauth_config(config_service, _get_config_path_for_instance(connector_id)))
        stored_auth = _auth_section(cast(object, saved))
        # The auth type is fixed once a connector exists: the instance's wins.
        fixed_type = instance.get("authType") or stored_auth.get("authType")
        if fixed_type:
            auth = {**auth, "authType": fixed_type}
    if kept_secret_follows_new_address(
        auth, stored_auth, secret_auth_fields, await _auth_schema_fields(connector_registry, connector_type)
    ):
        return ConnectionCheckResult(success=False, message=CREDENTIAL_REENTRY_MESSAGE).model_dump()
    # The save would refuse these settings anyway; the form says why before it tries.
    problem = _auth_save_problem(connector_type, auth, stored_auth, scope=scope)
    if problem:
        return ConnectionCheckResult(success=False, message=problem).model_dump()
    auth = {**(stored_auth or {}), **auth}

    try:
        result = await connector_cls.check_connection(
            auth, logger, public_only=public_only_for_scope(scope)
        )
    except Exception:
        logger.error("Connection check for %s failed", connector_type, exc_info=True)
        result = ConnectionCheckResult(
            success=False,
            message="The connection could not be tested. Please try again.",
        )
    return result.model_dump()


@router.get(
    "/api/v1/connectors/network/egress-ips",
    dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))],
)
async def get_connector_egress_ips() -> dict[str, Any]:
    """Public IPs connectors connect from, for users to allow in their firewalls."""
    return {"success": True, "egressIps": await get_egress_ips()}

@router.get("/api/v1/connectors/agents/active", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
async def get_active_agent_instances(
    request: Request,
    scope: str | None = Query(None, description="personal | team"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=200),
    search: str | None = Query(None, description="Search by instance name/type/group")
) -> dict[str, Any]:
    """
    Get all active agent instances for the current user.

    Args:
        request: FastAPI request object
        scope: Optional scope filter (personal/team)
        page: Page number (1-indexed)
        limit: Number of items per page
        search: Optional search query
    Returns:
        Dictionary with active agent instances
    """
    container = request.app.container
    logger = container.logger()
    try:
        logger.info("Getting active agent instances")
        connector_registry = request.app.state.connector_registry
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")
        is_admin = is_request_admin(request)
        if not user_id or not org_id:
            raise HTTPException(
                status_code=HttpStatusCode.UNAUTHORIZED.value,
                detail="User not authenticated"
            )

        if scope and scope not in allowed_connector_list_scopes:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"Invalid scope. Must be one of: {', '.join(sorted(allowed_connector_list_scopes))}"
            )
        connectors = await connector_page_inside_connection(request, partial(
            connector_registry.get_active_agent_connector_instances,
            user_id=user_id,
            org_id=org_id,
            is_admin=is_admin,
            scope=scope,
            search=search,
        ), page=page, limit=limit)

        return {
                "success": True,
                **connectors
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting active agent instances: {str(e)}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load your agents")
        ) from e


# ============================================================================
# OAuth Config Management Endpoints
# ============================================================================

@router.get("/api/v1/oauth/registry", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
async def get_oauth_config_registry(
    request: Request,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=200),
    search: str | None = Query(None, description="Search by name/group/description"),
) -> dict[str, Any]:
    """
    Get all available connector/toolset types that have OAuth configurations registered.

    This endpoint returns connector/toolset types from the OAuth config registry that can be used
    to create OAuth config instances. It includes auth schema fields needed for creating OAuth configs.

    Args:
        request: FastAPI request object
        page: Page number (1-indexed)
        limit: Number of items per page
        search: Optional search query

    Returns:
        Dictionary with success status and list of available OAuth-enabled connectors/toolsets
        Each connector includes auth schema fields for OAuth configuration

    Raises:
        HTTPException: 500 if error occurs
    """
    container = request.app.container
    logger = container.logger()

    try:
        from app.connectors.core.registry.oauth_config_registry import (
            get_oauth_config_registry,
        )

        # Get OAuth config registry (completely independent, no connector registry required)
        oauth_registry = get_oauth_config_registry()

        # Get paginated and filtered connectors from registry
        # This uses only OAuth config metadata and auth fields, making it generic and independent
        result = await oauth_registry.get_oauth_config_registry_connectors(
            page=page,
            limit=limit,
            search=search
        )

        return {
            "success": True,
            **result
        }

    except Exception as e:
        logger.error(f"Error getting OAuth config registry: {str(e)}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load the list of sign-in apps")
        ) from e


@router.get("/api/v1/oauth/registry/{connector_type}", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
async def get_oauth_config_registry_by_type(
    connector_type: str,
    request: Request,
) -> dict[str, Any]:
    """
    Get OAuth registry information for a specific connector type.

    This endpoint returns the OAuth configuration details for a single connector type,
    including auth fields, documentation links, and other metadata. This is more efficient
    than fetching the entire registry when you only need one connector's information.

    Args:
        connector_type: Type of connector (e.g., "Gmail", "Drive")
        request: FastAPI request object

    Returns:
        Dictionary with success status and connector registry information

    Raises:
        HTTPException: 404 if connector type not found, 500 if error occurs
    """
    container = request.app.container
    logger = container.logger()

    try:
        from app.connectors.core.registry.oauth_config_registry import (
            get_oauth_config_registry,
        )

        # Get OAuth config registry (completely independent, no connector registry required)
        oauth_registry = get_oauth_config_registry()

        # Get connector registry info for the specific connector type
        connector_info = oauth_registry.get_connector_registry_info(connector_type)

        if not connector_info:
            logger.warning("OAuth config registry info not found for this connector type")
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="OAuth configuration not found for this connector type"
            )

        return {
            "success": True,
            "connector": connector_info
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting OAuth config registry for {connector_type}: {str(e)}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load the list of sign-in apps")
        ) from e


@router.get("/api/v1/oauth", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
@inject
async def get_all_oauth_configs(
    request: Request,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=200),
    search: str | None = Query(None, description="Search by instance name/group/description"),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Get all OAuth configurations across all connector types with pagination and search.

    Optimized implementation:
    - Parallel etcd fetches using asyncio.gather
    - Early filtering by org_id during extraction
    - Efficient list comprehension for search
    - Optimized sorting with tuple key

    Args:
        request: FastAPI request object
        page: Page number (1-indexed)
        limit: Number of items per page
        search: Optional search query
        config_service: Injected configuration service

    Returns:
        Dictionary with list of OAuth configs and pagination info
    """
    container = request.app.container
    logger = container.logger()

    try:
        # Get and validate user context
        user_context = _get_user_context(request)

        # Get all connector types that support OAuth from registry (completely independent)
        from app.connectors.core.registry.oauth_config_registry import (
            get_oauth_config_registry,
        )
        oauth_registry = get_oauth_config_registry()

        # Get all OAuth-enabled connector types
        oauth_connector_names = oauth_registry.get_oauth_connectors()

        if not oauth_connector_names:
            return {
                "success": True,
                "oauthConfigs": [],
                "pagination": {
                    "page": page,
                    "limit": limit,
                    "search": search,
                    "totalItems": 0,
                    "totalPages": 0,
                    "hasNext": False,
                    "hasPrev": False
                }
            }

        # Fetch OAuth configs for all connector types in PARALLEL
        # This is the key optimization - all etcd calls happen concurrently
        async def fetch_configs_for_type(connector_type: str) -> list[dict[str, Any]]:
            """Fetch and filter configs for a single connector type"""
            try:
                oauth_configs = await _get_oauth_configs_from_etcd(connector_type, config_service)
                # Filter by org and extract fields in one pass
                filtered_configs = []
                for config in oauth_configs:
                    # The org's apps only: people's own apps are not managed here.
                    if config.get("orgId") == user_context["org_id"] and oauth_app_owner(config) is None:
                        config_info = _extract_essential_oauth_fields(config, connector_type)
                        filtered_configs.append(config_info)
                return filtered_configs
            except (SecretUnavailable, ConfigStoreUnavailable):
                raise
            except Exception as e:
                logger.warning(f"Error fetching OAuth configs for {connector_type}: {e}")
                return []

        # Types whose names differ only in case or spaces (a connector's "Github", an action's "GitHub")
        # share one stored list: read each list once, or its apps are listed once per type.
        types_by_path: dict[str, str] = {}
        for connector_type in oauth_connector_names:
            types_by_path.setdefault(_get_oauth_config_path(connector_type), connector_type)

        # Execute all etcd fetches in parallel
        results = await asyncio.gather(*[
            fetch_configs_for_type(connector_type)
            for connector_type in types_by_path.values()
        ], return_exceptions=True)

        # An app list with a hole where an unreadable one is would read as "that app is gone".
        for result in results:
            if isinstance(result, (SecretUnavailable, ConfigStoreUnavailable)):
                raise result

        # Flatten results efficiently - filter out exceptions and extend in one pass
        all_configs = []
        for result in results:
            if isinstance(result, list):
                all_configs.extend(result)
            elif isinstance(result, Exception):
                logger.warning(f"Error in parallel fetch: {result}", exc_info=result)

        # Apply search filter if provided (optimized single-pass filter)
        if search:
            search_lower = search.lower()
            all_configs = [
                config for config in all_configs
                if (
                    search_lower in (config.get(OAUTH_INSTANCE_NAME) or "").lower() or
                    search_lower in (config.get("appGroup") or "").lower() or
                    search_lower in (config.get("appDescription") or "").lower() or
                    search_lower in (config.get("connectorType") or "").lower() or
                    any(search_lower in (cat or "").lower() for cat in (config.get("appCategories") or []))
                )
            ]

        # Sort by updated timestamp (newest first) - single pass with tuple key
        all_configs.sort(
            key=lambda x: (
                -(x.get("updatedAtTimestamp") or x.get("createdAtTimestamp") or 0),
                (x.get(OAUTH_INSTANCE_NAME) or "").lower()
            )
        )

        # Apply pagination
        total_items = len(all_configs)
        total_pages = (total_items + limit - 1) // limit
        start_idx = (page - 1) * limit
        end_idx = start_idx + limit
        paginated_configs = all_configs[start_idx:end_idx]

        return {
            "success": True,
            "oauthConfigs": paginated_configs,
            "pagination": {
                "page": page,
                "limit": limit,
                "search": search,
                "totalItems": total_items,
                "totalPages": total_pages,
                "hasNext": page < total_pages,
                "hasPrev": page > 1
            }
        }

    except (HTTPException, SecretUnavailable):
        raise
    except Exception as e:
        logger.error(f"Error getting all OAuth configs: {e}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load your sign-in apps")
        ) from e


def _apply_tenant_to_microsoft_oauth_url(url: str, tenant_id: str | None) -> str:
    """
    Substitute the tenant segment in a Microsoft login URL.

    Microsoft OAuth URLs are of the form:
        https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize
        https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token

    If tenant_id is provided and is not empty / "common" / "organizations" / "consumers",
    we replace the current tenant segment with the supplied value so that
    single-tenant Azure AD applications (which cannot use the /common endpoint)
    can authenticate successfully.

    Args:
        url: The OAuth URL to modify
        tenant_id: The tenant ID to substitute (optional)

    Returns:
        Modified URL with tenant substituted, or original URL if not applicable
    """
    if not url or "login.microsoftonline.com" not in url:
        return url

    # Normalize – treat blank or multi-tenant keywords as no-op
    tenant = (tenant_id or "").strip()
    if not tenant or tenant.lower() in ("common", "organizations", "consumers"):
        return url

    # Replace the tenant segment — URL looks like:
    #   https://login.microsoftonline.com/<current_tenant>/oauth2/...
    return re.sub(
        r"(https://login\.microsoftonline\.com/)[^/]+(/)",
        rf"\g<1>{tenant}\2",
        url,
        count=1,
    )


def _get_oauth_config_path(connector_type: str) -> str:
    """
    Get etcd configuration path for OAuth configs of a connector type.

    Args:
        connector_type: Type of connector (e.g., "GOOGLE_DRIVE", "SLACK")

    Returns:
        Configuration path in etcd
    """
    normalized_type = connector_type.lower().replace(" ", "")
    return f"/services/oauth/{normalized_type}"


def _generate_oauth_config_id() -> str:
    """Generate a unique ID for OAuth config"""
    import uuid
    return str(uuid.uuid4())


def _get_oauth_field_names_from_registry(connector_type: str) -> list[str]:
    """
    Get OAuth field names from the OAuth config registry for a connector type.
    This makes the code generic and maintainable - no hardcoded field names.

    Args:
        connector_type: Type of connector

    Returns:
        List of OAuth field names (e.g., ["clientId", "clientSecret", "domain", ...])
    """
    try:
        from app.connectors.core.registry.oauth_config_registry import (
            get_oauth_config_registry,
        )

        oauth_registry = get_oauth_config_registry()
        oauth_config = oauth_registry.get_config(connector_type)

        if not oauth_config or not oauth_config.auth_fields:
            # Return default/common OAuth fields as fallback
            return [AuthFieldKeys.CLIENT_ID, AuthFieldKeys.CLIENT_SECRET]

        # Extract field names from auth_fields
        return [field.name for field in oauth_config.auth_fields]
    except SecretUnavailable:
        raise
    except Exception:
        # Fallback to common OAuth fields if registry lookup fails
        return [AuthFieldKeys.CLIENT_ID, AuthFieldKeys.CLIENT_SECRET]


def _get_required_oauth_field_names_from_registry(connector_type: str) -> list[str]:
    """OAuth auth-field names the registry marks ``required`` (client ID and secret if unknown)."""
    try:
        from app.connectors.core.registry.oauth_config_registry import (
            get_oauth_config_registry,
        )

        oauth_config = get_oauth_config_registry().get_config(connector_type)
        if not oauth_config or not oauth_config.auth_fields:
            return [AuthFieldKeys.CLIENT_ID, AuthFieldKeys.CLIENT_SECRET]
        return [field.name for field in oauth_config.auth_fields if field.required]
    except SecretUnavailable:
        raise
    except Exception:
        return [AuthFieldKeys.CLIENT_ID, AuthFieldKeys.CLIENT_SECRET]


def _placeholder_oauth_urls(connector_type: str) -> dict[str, str]:
    """Registry default authorize and token URLs that stand in for the admin's own.

    Only a connector that asks the admin for these URLs (ServiceNow) has them, and its
    defaults point at a placeholder host. A client secret must never be sent there.
    """
    try:
        from app.connectors.core.registry.oauth_config_registry import (
            get_oauth_config_registry,
        )

        oauth_config = get_oauth_config_registry().get_config(connector_type)
    except SecretUnavailable:
        raise
    except Exception:
        return {}
    if not oauth_config or not oauth_config.auth_fields:
        return {}
    asked_for = {field.name for field in oauth_config.auth_fields}
    defaults = {
        AuthFieldKeys.AUTHORIZE_URL: oauth_config.authorize_url,
        AuthFieldKeys.TOKEN_URL: oauth_config.token_url,
    }
    return {name: url for name, url in defaults.items() if name in asked_for and url}


def _get_secret_oauth_field_names_from_registry(connector_type: str) -> set[str]:
    """OAuth auth-field names marked ``is_secret=True`` in the registry.

    These are the fields that must NOT be persisted on the connector-instance
    auth config because they live exclusively on the shared OAuth-app config
    (e.g. ``clientSecret``). Non-secret OAuth fields like ``instanceUrl``,
    ``clientId``, ``authorizeUrl``, ``tokenUrl`` are intentionally excluded so
    they remain on the instance config where runtime code (API clients, token
    refresh) actually reads them from.
    """
    try:
        from app.connectors.core.registry.oauth_config_registry import (
            get_oauth_config_registry,
        )

        oauth_registry = get_oauth_config_registry()
        oauth_config = oauth_registry.get_config(connector_type)

        if not oauth_config or not oauth_config.auth_fields:
            return {AuthFieldKeys.CLIENT_SECRET}

        return {field.name for field in oauth_config.auth_fields if field.is_secret}
    except SecretUnavailable:
        raise
    except Exception:
        return {AuthFieldKeys.CLIENT_SECRET}


async def _create_or_update_oauth_config(
    connector_type: str,
    auth_config: dict[str, Any],
    instance_name: str,
    user_id: str,
    org_id: str,
    *,
    is_admin: bool,
    config_service: ConfigurationService,
    base_url: str,
    oauth_app_id: str | None = None,
    logger: logging.Logger | None = None,
    connector_scope: str | None = None,
    owner_user_id: str | None = None,
    attempted_app_ids: list[str] | None = None,
) -> str | None:
    """
    Create or update an OAuth config based on auth_config fields.
    This is a reusable function that extracts OAuth fields dynamically from the registry.

    Args:
        connector_type: Type of connector
        auth_config: Auth configuration dictionary with OAuth fields
        instance_name: Name for the OAuth config instance
        user_id: User ID creating/updating the config
        org_id: Organization ID
        is_admin: Whether user is admin
        config_service: Configuration service instance
        base_url: Base URL for OAuth redirects
        oauth_app_id: Optional existing OAuth app ID to update
        logger: Optional logger instance
        owner_user_id: Owner of a created app (a personal app); None creates an org app
        attempted_app_ids: receives the id of the app this call is about to save, before the write (a write that answers
            failure may still have landed)

    Returns:
        OAuth config ID if created/updated successfully; None when the app to update is gone or the store answers
        False without raising. A failed store call raises.
    """
    if logger is None:
        import logging
        logger = logging.getLogger(__name__)

    _check_oauth_app_urls(connector_type, auth_config)

    # Get OAuth field names from registry (dynamic, no hardcoding)
    oauth_field_names = _get_oauth_field_names_from_registry(connector_type)

    # Get OAuth configs for this connector type
    oauth_config_path = _get_oauth_config_path(connector_type)
    # Read, change and write in one compare-and-set: a value that cannot be read raises
    # (503, nothing written) instead of reading as an empty list and being replaced. The
    # whole list is written back, and people save their own apps into it.
    saved_app_id: str | None = None

    async def _apply(oauth_configs: Any) -> Any:  # noqa: ANN401
        nonlocal saved_app_id
        saved_app_id = None
        target_app_id = oauth_app_id
        if not isinstance(oauth_configs, list):
            oauth_configs = []

        if target_app_id:
            # Update existing OAuth config (when user selects existing OAuth app and provides credentials)
            # This allows overriding/updating existing OAuth config credentials
            oauth_config = None
            for idx, oauth_cfg in enumerate(oauth_configs):
                if oauth_cfg.get("_id") == target_app_id and _may_edit_oauth_app(
                    oauth_cfg, user_id=user_id, org_id=org_id, is_admin=is_admin, connector_scope=connector_scope
                ):
                    # Update the config with new credentials from form
                    if OAuthConfigKeys.CONFIG not in oauth_cfg:
                        oauth_cfg[OAuthConfigKeys.CONFIG] = {}

                    typed = {n: _oauth_field_value(auth_config, n) for n in oauth_field_names}
                    if reuses_secret_for_new_destination(
                        {k: v for k, v in typed.items() if v is not None},
                        oauth_cfg[OAuthConfigKeys.CONFIG],
                        {k: oauth_cfg.get(k) for k in OAUTH_DESTINATION_KEYS},
                    ):
                        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=CREDENTIAL_REENTRY_MESSAGE)

                    # Update all OAuth credential fields dynamically from auth_config
                    # This allows overriding existing OAuth config credentials
                    for field_name in oauth_field_names:
                        # Try both camelCase and snake_case variants
                        value = auth_config.get(field_name) or auth_config.get(
                            field_name.replace("Id", "_id").replace("Secret", "_secret")
                        )
                        # Update field if value is provided (including empty strings for clearing)
                        if value is not None:
                            oauth_cfg[OAuthConfigKeys.CONFIG][field_name] = value
                            # The app's top-level provider URLs, which some readers use,
                            # follow a new value; the fill-in below keeps an existing one.
                            if value and field_name in (AuthFieldKeys.AUTHORIZE_URL, AuthFieldKeys.TOKEN_URL):
                                oauth_cfg[field_name] = value
                        # If value is None and field exists, keep existing value

                    # Ensure OAuth infrastructure fields (prefer config URLs, then registry)
                    await _update_oauth_infrastructure_fields(oauth_cfg, connector_type, config_service, base_url)

                    oauth_cfg["updatedAtTimestamp"] = get_epoch_timestamp_in_ms()
                    oauth_cfg["updatedBy"] = user_id
                    # The planned name: the request's, or the app's own when it sent none.
                    oauth_cfg[OAUTH_INSTANCE_NAME] = instance_name
                    oauth_configs[idx] = oauth_cfg
                    oauth_config = oauth_cfg
                    logger.info(f"Updated existing OAuth config for connector {connector_type}")
                    break

            if not oauth_config:
                if owner_user_id and not _has_required_oauth_credentials(auth_config, connector_type):
                    # Gone since the save was planned: part of a client is no app to sign in with.
                    logger.warning(f"OAuth app to update is gone for {connector_type}; part of a client creates nothing")
                    return NO_CHANGE
                logger.warning(f"OAuth config not found or access denied for {connector_type}, will create new one if credentials provided")
                target_app_id = None  # Will create new one below if credentials are provided

        if not target_app_id:
            # Create new OAuth config
            logger.info(f"Auto-creating OAuth config for connector {connector_type}")

            now = get_epoch_timestamp_in_ms()
            new_oauth_config = {
                "_id": _generate_oauth_config_id(),
                OAUTH_INSTANCE_NAME: instance_name,
                "connectorType": connector_type,
                "userId": user_id,
                "orgId": org_id,
                "config": {},
                "createdAtTimestamp": now,
                "updatedAtTimestamp": now,
                "createdBy": user_id,
                "updatedBy": user_id,
                # Without connectorScope, scope-filtered lists (the connector
                # panel's OAuth app picker) never show this app.
                **oauth_create_extra_fields(
                    connector_scope=connector_scope,
                    oauth_instance_name=instance_name,
                ),
            }
            if owner_user_id:
                new_oauth_config[OAUTH_APP_OWNER_FIELD] = owner_user_id

            # Populate all OAuth credential fields dynamically from auth_config first
            for field_name in oauth_field_names:
                # Try both camelCase and snake_case variants
                value = auth_config.get(field_name) or auth_config.get(
                    field_name.replace("Id", "_id").replace("Secret", "_secret")
                )
                if value is not None:
                    new_oauth_config[OAuthConfigKeys.CONFIG][field_name] = value

            # Then set infrastructure fields (prefer config URLs, then registry)
            await _update_oauth_infrastructure_fields(new_oauth_config, connector_type, config_service, base_url)

            # A person's own app is never the org's default, which others' connectors may fall back to.
            if not owner_user_id:
                ensure_oauth_default(oauth_configs, new_oauth_config, org_id)

            oauth_configs.append(new_oauth_config)
            target_app_id = new_oauth_config["_id"]
            logger.info(f"Created new OAuth config for connector {connector_type}")

        saved_app_id = target_app_id
        if attempted_app_ids is not None:
            # Before the write: a write that answers failure may still have landed.
            attempted_app_ids.append(target_app_id)
        return oauth_configs

    # False: nothing to save (the app to update is gone), or the store refused the write without raising.
    if not await update_config_changed(config_service, oauth_config_path, _apply, default=[]):
        if saved_app_id:
            logger.error(f"Failed to save OAuth config for connector {connector_type}")
        return None
    if saved_app_id:
        logger.info(f"Successfully saved OAuth config for connector {connector_type}")
    return saved_app_id


async def _get_oauth_configs_from_etcd(
    connector_type: str,
    config_service: ConfigurationService
) -> list[dict[str, Any]]:
    """
    Get OAuth configs from etcd for a connector type.
    Optimized to use cache when available.

    Args:
        connector_type: Type of connector
        config_service: Configuration service instance

    Returns:
        List of OAuth configs (empty list if none found)
    """
    config_path = _get_oauth_config_path(connector_type)
    # A copy: the uncached read still leaves the list it returns in the store's cache, and a route that
    # changes an app and is then refused (a stored http destination) must not change later cached reads.
    oauth_configs = copy.deepcopy(
        await config_service.get_config(config_path, default=[], use_cache=False, raise_on_error=True)
    )
    return oauth_configs if isinstance(oauth_configs, list) else []


async def _read_oauth_configs_for_create(
    connector_type: str,
    config_service: ConfigurationService,
) -> tuple[list[dict[str, Any]], ConfigSnapshot | None]:
    """:func:`_read_oauth_configs_for_update` for creating an app: an explicit replacement (``replaceUnreadable``) may
    also start a list over when the stored one cannot be read. The snapshot is then ``None``, and the new list is written
    by :func:`_save_oauth_configs` through ``update_config``, which checks the grant and the fresh client secret."""
    path = _get_oauth_config_path(connector_type)
    try:
        return await _read_oauth_configs_for_update(connector_type, config_service)
    except SecretUnavailable:
        if not replacement_allowed(path):
            raise
        return [], None


async def _save_oauth_configs(
    config_service: ConfigurationService,
    path: str,
    snapshot: ConfigSnapshot | None,
    configs: list[dict[str, Any]],
) -> None:
    if snapshot is None:
        await config_service.update_config(path, start_over_unless_readable(path, configs), default=[])
    else:
        await config_service.write_config_if_unchanged(path, snapshot, configs)



async def _read_oauth_configs_for_update(
    connector_type: str,
    config_service: ConfigurationService,
) -> tuple[list[dict[str, Any]], ConfigSnapshot]:
    """The connector type's OAuth apps for a change, plus the snapshot the save is checked against.

    Unlike :func:`_get_oauth_configs_from_etcd`, an unreadable value raises (503) and the
    read skips the cache, so the save can only replace the list that was read.
    """
    snapshot = await config_service.read_config_for_update(_get_oauth_config_path(connector_type), default=[])
    return (snapshot.value if isinstance(snapshot.value, list) else []), snapshot


def _extract_essential_oauth_fields(oauth_config: dict[str, Any], connector_type: str) -> dict[str, Any]:
    """
    Extract only essential, non-sensitive fields from an OAuth config.
    Returns camelCase for frontend consistency.

    Args:
        oauth_config: Full OAuth config dictionary from etcd
        connector_type: Type of connector (fallback if not in config)

    Returns:
        Dictionary with only essential fields in camelCase
    """
    return {
        "_id": oauth_config.get("_id"),
        OAUTH_INSTANCE_NAME: oauth_config.get(OAUTH_INSTANCE_NAME),  # camelCase for frontend
        "iconPath": oauth_config.get("iconPath", "/icons/connectors/default.svg"),
        "appGroup": oauth_config.get("appGroup", ""),
        "appDescription": oauth_config.get("appDescription", ""),
        "appCategories": oauth_config.get("appCategories", []),
        "connectorType": oauth_config.get("connectorType", connector_type),
        "createdAtTimestamp": oauth_config.get("createdAtTimestamp"),
        "updatedAtTimestamp": oauth_config.get("updatedAtTimestamp")
    }


def _find_oauth_config_by_id(
    oauth_configs: list[dict[str, Any]],
    config_id: str,
    org_id: str
) -> dict[str, Any] | None:
    """
    Find an OAuth config by ID within the same organization.

    Args:
        oauth_configs: List of OAuth configs
        config_id: Config ID to find
        org_id: Organization ID for filtering

    Returns:
        OAuth config if found and accessible, None otherwise
    """
    for config in oauth_configs:
        if config.get("_id") == config_id:
            config_org_id = config.get("orgId")
            if config_org_id == org_id:
                return config
    return None


async def _validate_oauth_app_before_creation(
    connector_type: str,
    config: dict[str, Any] | None,
    oauth_config_id: str | None,
    instance_name: str,
    user_id: str,
    org_id: str,
    *,
    is_admin: bool,
    connector_scope: str,
    config_service: ConfigurationService,
    container: object,
) -> None:
    """Refuse a new OAUTH connector's OAuth app choice before the connector instance exists.

    With OAuth fields, the app write is planned as it will run (name conflicts per owner, every
    required field for a personal app). Without them, a named app must be one the caller may
    link, and a member must name one: an admin may set the app up later, a member has no other way.

    Raises:
        HTTPException: 400 when there is nothing to sign in with or a personal app lacks fields,
            404 when the named app does not exist or isn't the caller's to use, 409 on a name conflict.
    """
    auth = (config or {}).get(OAuthConfigKeys.AUTH) or {}
    if not isinstance(auth, dict):
        auth = {}
    if _has_oauth_credentials(auth, connector_type):
        await _plan_oauth_app_write(
            connector_type,
            auth,
            instance_name,
            user_id,
            org_id,
            is_admin=is_admin,
            config_service=config_service,
            oauth_config_id=oauth_config_id,
            connector_scope=connector_scope,
            require_complete=True,
        )
        return

    app_id = oauth_config_id or auth.get(OAuthConfigKeys.OAUTH_CONFIG_ID)
    if app_id:
        linkable = await _resolve_linkable_oauth_app(
            container, connector_type, org_id, app_id, config_service,
            user_id=user_id, connector_scope=connector_scope,
        )
        if not linkable:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail=f"OAuth config {app_id} not found or access denied",
            )
    elif not is_admin:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="Select an OAuth app, or enter your own OAuth app's client ID and secret.",
        )


@router.post("/api/v1/oauth/{connector_type}", dependencies=[Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE))])
@inject
async def create_oauth_config(
    connector_type: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Create a new OAuth configuration for a connector type (Admin only).

    Request body should contain:
    - oauthInstanceName: Name for this OAuth config instance
    - config: Dictionary containing all auth fields (client_id, client_secret, etc.)

    Args:
        connector_type: Type of connector (e.g., "GOOGLE_DRIVE", "SLACK")
        request: FastAPI request object
        config_service: Injected configuration service

    Returns:
        Dictionary with created OAuth config details (essential fields only)

    Raises:
        HTTPException: 400 for invalid data, 403 if not admin, 409 if name already exists
    """
    container = request.app.container
    logger = container.logger()

    try:
        # Get and validate user context (admin only)
        user_context = _get_user_context(request)
        _validate_admin_only(is_admin=user_context["is_admin"], action="create OAuth configurations")

        body = await read_json_object(request)
        oauth_instance_name = text_field(body, OAUTH_INSTANCE_NAME)
        config = strip_redacted_fields(body.get(ConnectorRequestKeys.CONFIG, {}) or {})
        base_url = body.get(ConnectorRequestKeys.BASE_URL, "")
        connector_registry = getattr(request.app.state, "connector_registry", None)
        connector_scope = default_connector_scope(
            connector_type,
            connector_registry,
            body.get("connectorScope"),
        )

        if not oauth_instance_name:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="oauthInstanceName is required"
            )

        if not config:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="config is required"
            )
        _check_oauth_app_urls(connector_type, config)

        # Get OAuth config from registry (completely independent)
        # OAuth configs are self-contained and don't depend on connector/toolset registries
        from app.connectors.core.registry.oauth_config_registry import (
            get_oauth_config_registry,
        )
        oauth_registry = get_oauth_config_registry()

        # Get metadata
        metadata = oauth_registry.get_metadata(connector_type)
        icon_path = metadata.get("iconPath", "/icons/connectors/default.svg")
        app_group = metadata.get("appGroup", "")
        app_description = metadata.get("appDescription", "")
        app_categories = metadata.get("appCategories", [])

        # Get existing OAuth configs for this connector type
        existing_configs, oauth_snapshot = await _read_oauth_configs_for_create(connector_type, config_service)

        # Check if name already exists (within same org)
        _check_oauth_name_conflict(
            existing_configs, oauth_instance_name, user_context["org_id"]
        )

        # Create new OAuth config
        new_config = {
            "_id": _generate_oauth_config_id(),
            OAUTH_INSTANCE_NAME: oauth_instance_name,
            "userId": user_context["user_id"],
            "orgId": user_context["org_id"],
            "config": config,  # Full config with sensitive fields
            "iconPath": icon_path,
            "appGroup": app_group,
            "appDescription": app_description,
            "appCategories": app_categories,
            "connectorType": connector_type,
            "createdAtTimestamp": get_epoch_timestamp_in_ms(),
            "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
            "createdBy": user_context["user_id"],
            "updatedBy": user_context["user_id"],
            **oauth_create_extra_fields(
                connector_scope=connector_scope,
                oauth_instance_name=oauth_instance_name,
            ),
        }

        # Store OAuth infrastructure fields from registry (needed for OAuth flow)
        await _update_oauth_infrastructure_fields(new_config, connector_type, config_service, base_url)

        ensure_oauth_default(existing_configs, new_config, user_context["org_id"])

        # Add to existing configs
        existing_configs.append(new_config)

        # Save to etcd; refused (409) if the list changed since it was read
        config_path = _get_oauth_config_path(connector_type)
        await _save_oauth_configs(config_service, config_path, oauth_snapshot, existing_configs)

        logger.info(f"Created OAuth config '{oauth_instance_name}' for {connector_type}")

        # Return only essential fields (no sensitive config data) - camelCase for frontend
        return {
            "success": True,
            "oauthConfig": _extract_essential_oauth_fields(new_config, connector_type),
            "message": "OAuth configuration created successfully"
        }

    except (HTTPException, SecretUnavailable, ConfigConflict):
        raise
    except Exception as e:
        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="oauth_app_create", connector_type=connector_type)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("save this sign-in app")
        ) from e


@router.get("/api/v1/oauth/{connector_type}", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
@inject
async def list_oauth_configs(
    connector_type: str,
    request: Request,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=200),
    search: str | None = Query(None, description="Search by instance name/group/description"),
    scope: str | None = Query(None, description="Filter by connectorScope"),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    List all OAuth configurations for a connector type with pagination and search.

    Args:
        connector_type: Type of connector
        request: FastAPI request object
        page: Page number (1-indexed)
        limit: Number of items per page
        search: Optional search query
        config_service: Injected configuration service

    Returns:
        Dictionary with list of OAuth configs and pagination info

    Security & Performance:
        - Admins automatically receive full config details (includes credentials)
        - Non-admins receive only essential fields (credentials excluded)
        - Decision is made server-side based on authentication, not client request
        - This eliminates the need for a second API call for admins, improving performance
    """
    container = request.app.container
    logger = container.logger()

    try:
        # Get and validate user context (from authentication headers, not query params!)
        user_context = _get_user_context(request)

        # Get OAuth configs for this connector type (edition-aware inheritance)
        config_path = _get_oauth_config_path(connector_type)
        oauth_configs = await resolve_oauth_configs(
            container,
            config_path,
            user_context["org_id"],
            config_service,
            scope=scope,
        )
        # Before pagination, so the counts don't reveal apps the caller can't see: the org's
        # apps and the caller's own; for a team connector's picker, the org's only.
        oauth_configs = [
            app for app in oauth_configs
            if oauth_app_usable_by(app, user_context["user_id"])
            and not (oauth_app_owner(app) is not None and (scope or "").lower() == ConnectorScope.TEAM.value)
        ]
        own_app_ids = {app.get("_id") for app in oauth_configs if oauth_app_owner(app) is not None}

        # Get OAuth config registry and use its pagination/search logic (completely independent)
        from app.connectors.core.registry.oauth_config_registry import (
            get_oauth_config_registry,
        )
        oauth_registry = get_oauth_config_registry()

        # Security: Backend automatically decides what data to return based on user role
        # Admins get full config (performance optimization - no second API call needed)
        # Non-admins get only essential fields (credentials are always excluded)
        result = await oauth_registry.get_oauth_configs_for_connector(
            connector_type=connector_type,
            oauth_configs=oauth_configs,
            org_id=user_context["org_id"],
            page=page,
            limit=limit,
            search=search,
            include_full_config=True,  # Always true - registry method filters based on is_admin
            is_admin=user_context["is_admin"]  # Server-side authorization check
        )

        # Rows can be the stored documents themselves, so build copies rather than edit them.
        oauth_configs_out = result.get("oauthConfigs", [])
        if user_context["is_admin"]:
            reveal = can_reveal_secrets(request)
            oauth_configs_out = [
                {
                    **row,
                    OAuthConfigKeys.CONFIG: mask_oauth_config_for_response(
                        row, user_context["org_id"], is_admin=True, reveal=reveal
                    )["config"],
                }
                if isinstance(row.get(OAuthConfigKeys.CONFIG), dict)
                else row
                for row in oauth_configs_out
            ]
        # The caller's own app is listed by name only: its secret never travels back.
        oauth_configs_out = [
            {**_extract_essential_oauth_fields(row, connector_type), "personal": True}
            if row.get("_id") in own_app_ids
            else row
            for row in oauth_configs_out
        ]

        # Return camelCase for frontend consistency
        return {
            "success": True,
            "oauthConfigs": oauth_configs_out,
            "pagination": result.get("pagination", {})
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing OAuth configs for {connector_type}: {e}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load your sign-in apps")
        ) from e


@router.get("/api/v1/oauth/{connector_type}/{config_id}", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ))])
@inject
async def get_oauth_config_by_id(
    connector_type: str,
    config_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Get a specific OAuth configuration by ID.

    For admins: Returns full config including sensitive fields (clientId, clientSecret, etc.)
    For regular users: Returns only essential metadata (no sensitive config data)

    Args:
        connector_type: Type of connector
        config_id: OAuth config ID
        request: FastAPI request object
        config_service: Injected configuration service

    Returns:
        Dictionary with OAuth config details
        - For admins: Includes full config with sensitive fields
        - For regular users: Only essential metadata

    Raises:
        HTTPException: 404 if config not found
    """
    container = request.app.container
    logger = container.logger()

    try:
        # Get and validate user context
        user_context = _get_user_context(request)

        config_path = _get_oauth_config_path(connector_type)
        oauth_config = await resolve_oauth_config(
            container,
            config_path,
            user_context["org_id"],
            config_id,
            config_service,
        )

        # Someone else's own app answers like a missing one.
        if not oauth_config or not oauth_app_usable_by(oauth_config, user_context["user_id"]):
            logger.info("OAuth config not found or access denied")
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="OAuth config not found or access denied"
            )
        if oauth_app_owner(oauth_config) is not None:
            # The owner's own app, by name only: its secret never travels back.
            return {
                "success": True,
                "oauthConfig": {**_extract_essential_oauth_fields(oauth_config, connector_type), "personal": True},
            }

        masked = mask_oauth_config_for_response(
            oauth_config,
            user_context["org_id"],
            is_admin=user_context["is_admin"],
            reveal=can_reveal_secrets(request),
        )

        # For admins: return full config (edition may redact inherited secrets)
        if user_context["is_admin"]:
            oauth_payload = {
                "_id": oauth_config.get("_id"),
                OAUTH_INSTANCE_NAME: oauth_config.get(OAUTH_INSTANCE_NAME),  # camelCase
                "iconPath": oauth_config.get("iconPath", "/icons/connectors/default.svg"),
                "appGroup": oauth_config.get("appGroup", ""),
                "appDescription": oauth_config.get("appDescription", ""),
                "appCategories": oauth_config.get("appCategories", []),
                "connectorType": oauth_config.get("connectorType", connector_type),
                "createdAtTimestamp": oauth_config.get("createdAtTimestamp"),
                "updatedAtTimestamp": oauth_config.get("updatedAtTimestamp"),
                ConnectorRequestKeys.CONFIG: masked["config"],
            }
            if masked.get("inherited"):
                oauth_payload["inherited"] = True
            return {"success": True, "oauthConfig": oauth_payload}

        # For regular users: return only essential fields (no sensitive config data)
        essential = _extract_essential_oauth_fields(oauth_config, connector_type)
        if masked.get("inherited"):
            essential["inherited"] = True
        return {
            "success": True,
            "oauthConfig": essential,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting OAuth config {config_id} for {connector_type}: {e}")
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("load this sign-in app")
        ) from e


@router.put("/api/v1/oauth/{connector_type}/{config_id}", dependencies=[Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE))])
@inject
async def update_oauth_config(
    connector_type: str,
    config_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Update an existing OAuth configuration.

    Request body can contain:
    - oauthInstanceName: Updated name (optional)
    - config: Updated config dictionary (optional)

    Args:
        connector_type: Type of connector
        config_id: OAuth config ID
        request: FastAPI request object
        config_service: Injected configuration service

    Returns:
        Dictionary with updated OAuth config details

    Raises:
        HTTPException: 404 if config not found, 400 for invalid data
    """
    container = request.app.container
    logger = container.logger()

    try:
        # Get and validate user context (admin only)
        user_context = _get_user_context(request)
        _validate_admin_only(is_admin=user_context["is_admin"], action="update OAuth configurations")

        body = await read_json_object(request)
        new_name = body.get(OAUTH_INSTANCE_NAME)
        new_config = body.get(ConnectorRequestKeys.CONFIG)
        base_url = body.get(ConnectorRequestKeys.BASE_URL, "")

        # Get OAuth configs for this connector type
        oauth_configs, oauth_snapshot = await _read_oauth_configs_for_update(connector_type, config_service)

        # Find the config with matching ID (admin can update any config in their org)
        oauth_config, config_index = await _find_oauth_config_in_list(
            oauth_configs, config_id, user_context["org_id"], logger
        )

        if not oauth_config or config_index is None:
            await forbid_inherited_oauth_mutation(
                container,
                _get_oauth_config_path(connector_type),
                user_context["org_id"],
                config_id,
            )
            logger.info("OAuth config not found or access denied")
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="OAuth config not found or access denied"
            )

        # Check if new name conflicts with existing configs (within same org)
        if new_name and new_name.strip() != oauth_config.get(OAUTH_INSTANCE_NAME):
            new_name = new_name.strip()
            _check_oauth_name_conflict(
                oauth_configs, new_name, user_context["org_id"], exclude_index=config_index
            )

        # Update config
        if new_name:
            oauth_config[OAUTH_INSTANCE_NAME] = new_name.strip()
        if new_config:
            existing_cfg = oauth_config.get(OAuthConfigKeys.CONFIG, {}) or {}
            cleaned = strip_redacted_fields(new_config)
            if reuses_secret_for_new_destination(
                cleaned, existing_cfg, {k: oauth_config.get(k) for k in OAUTH_DESTINATION_KEYS}
            ):
                raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=CREDENTIAL_REENTRY_MESSAGE)
            merged = {**existing_cfg, **cleaned}
            _check_oauth_app_urls(connector_type, merged)
            oauth_config[OAuthConfigKeys.CONFIG] = merged
            # The app's top-level provider URLs, which the sign-in flow reads, follow a new value sent here,
            # so an edit that corrects one is checked and saved as sent; one it does not send is kept and checked.
            for key in (AuthFieldKeys.AUTHORIZE_URL, AuthFieldKeys.TOKEN_URL):
                if cleaned.get(key):
                    oauth_config[key] = cleaned[key]

        # Ensure OAuth infrastructure fields are present (if missing, add from registry)
        await _update_oauth_infrastructure_fields(oauth_config, connector_type, config_service, base_url)

        oauth_config["updatedAtTimestamp"] = get_epoch_timestamp_in_ms()
        oauth_config["updatedBy"] = user_context["user_id"]

        # Update in array
        oauth_configs[config_index] = oauth_config

        # Save to etcd; refused (409) if the list changed since it was read
        config_path = _get_oauth_config_path(connector_type)
        await config_service.write_config_if_unchanged(config_path, oauth_snapshot, oauth_configs)

        logger.info(f"Updated OAuth config {config_id} for {connector_type}")

        # Return only essential fields (no sensitive config data) - camelCase for frontend
        return {
            "success": True,
            "oauthConfig": _extract_essential_oauth_fields(oauth_config, connector_type),
            "message": "OAuth configuration updated successfully"
        }

    except (HTTPException, SecretUnavailable, ConfigConflict):
        raise
    except Exception as e:
        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="oauth_app_update", connector_type=connector_type, config_id=config_id)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("save this sign-in app")
        ) from e


@router.delete("/api/v1/oauth/{connector_type}/{config_id}", dependencies=[Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.CONNECTOR_DELETE))])
@inject
async def delete_oauth_config(
    connector_type: str,
    config_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Delete an OAuth configuration.

    Args:
        connector_type: Type of connector
        config_id: OAuth config ID
        request: FastAPI request object
        config_service: Injected configuration service

    Returns:
        Dictionary with success status

    Raises:
        HTTPException: 404 if config not found
    """
    container = request.app.container
    logger = container.logger()

    try:
        # The org's apps are an admin's to delete; a person's own app (from a personal connector) is theirs.
        user_context = _get_user_context(request)

        # Get OAuth configs for this connector type
        oauth_configs, oauth_snapshot = await _read_oauth_configs_for_update(connector_type, config_service)

        config_index = _own_oauth_app_index(oauth_configs, config_id, user_context["org_id"], user_context["user_id"])
        oauth_config = oauth_configs[config_index] if config_index is not None else None
        if oauth_config is None:
            _validate_admin_only(is_admin=user_context["is_admin"], action="delete OAuth configurations")
            oauth_config, config_index = await _find_oauth_config_in_list(
                oauth_configs, config_id, user_context["org_id"], logger
            )

        if not oauth_config or config_index is None:
            await forbid_inherited_oauth_mutation(
                container,
                _get_oauth_config_path(connector_type),
                user_context["org_id"],
                config_id,
            )
            logger.info("OAuth config not found or access denied")
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value,
                detail="OAuth config not found or access denied"
            )

        # May refuse while connectors use the app; what it returns runs once the app is gone.
        after_delete = await prepare_oauth_app_delete(container, request, user_context["org_id"], config_id)

        # Remove from array
        oauth_configs.pop(config_index)

        # Save to etcd (if empty array, still save it); refused (409) if the list changed since it was read
        config_path = _get_oauth_config_path(connector_type)
        await config_service.write_config_if_unchanged(config_path, oauth_snapshot, oauth_configs)

        if after_delete is not None:
            await after_delete()

        logger.info(f"Deleted OAuth config {config_id} for {connector_type}")

        return {
            "success": True,
            "message": f"OAuth configuration {config_id} deleted successfully"
        }

    except (HTTPException, SecretUnavailable, ConfigConflict):
        raise
    except Exception as e:
        log_failure(logger, "connector.route.failed", e, include_error_text=False, op="oauth_app_delete", connector_type=connector_type, config_id=config_id)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail=action_failed("delete this sign-in app")
        ) from e


async def _sync_interval_minutes(request: Request, connector_id: str) -> int | None:
    """How often the connector's own schedule runs, which is how soon a change at the source reaches PipesHub; None when it is not scheduled or unreadable."""
    try:
        config = await resolve_config_service(request.app.container, current_org_id()).get_config(_get_config_path_for_instance(connector_id))
        sync = (config or {}).get("sync") or {}
        minutes = int((sync.get("scheduledConfig") or {}).get("intervalMinutes") or 0)
        return minutes if str(sync.get("selectedStrategy", "")).upper() == "SCHEDULED" and minutes > 0 else None
    except Exception:
        logger.warning("Could not read the sync schedule of connector %s", connector_id)
        return None


async def _admin_connector_app(request: Request, connector_id: str, graph_provider: IGraphDBProvider) -> dict[str, Any]:
    """The connector's app document, for an admin who may read the whole connector. Everyone else gets the 404 of a missing one: a non-admin,
    another organisation's connector, another user's personal connector (the registry's read gate), and a connected app whose limit does not
    name the whole connector (its counts could not be limited)."""
    not_found_error = HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This connector"))
    org_id = current_org_id()
    user_id = request.state.user.get("userId")
    app = await get_document_or_503(graph_provider, connector_id, CollectionNames.APPS.value) if is_request_admin(request) else None
    if not app or not org_id or not await request.app.state.connector_registry.get_connector_instance(
        connector_id=connector_id, user_id=user_id, org_id=org_id, is_admin=True
    ):
        raise not_found_error
    if connection_limit(request.state.user) is not None:
        whole, _ = await connection_apps(request, graph_provider, org_id, user_id)
        if connector_id not in whole:
            raise not_found_error
    return app


@router.get("/api/v1/connectors/{connector_id}/permissions/status", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ)), Depends(keep_connector_inside_connection)])
async def get_permission_status(
    connector_id: str, request: Request, graph_provider: IGraphDBProvider = Depends(get_graph_provider)
) -> dict[str, Any]:
    """Admin only (`_admin_connector_app`)."""
    try:
        app = await _admin_connector_app(request, connector_id, graph_provider)
        return access_status.status(app, reach_minutes=await _sync_interval_minutes(request, connector_id), store_time=await store_now(graph_provider))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=action_failed("load this connector's permission status")
        ) from e


class PermissionFilterRequest(BaseModel):
    mode: Literal["inherit", "legacy", "scopes"]


@router.patch("/api/v1/connectors/{connector_id}/permissions/filter", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE)), Depends(keep_connector_inside_connection)])
async def set_permission_filter(
    connector_id: str, body: PermissionFilterRequest, request: Request, graph_provider: IGraphDBProvider = Depends(get_graph_provider)
) -> dict[str, Any]:
    """Admin only (`_admin_connector_app`). Sets the connector's own permission filter mode and answers with its `filter` status. `scopes` is
    refused (409, with the blockers) when this deployment cannot search any connector with the scope filter; `legacy` and `inherit` are always
    accepted, so a rollback never depends on the state it rolls back from."""
    try:
        app = await _admin_connector_app(request, connector_id, graph_provider)
        default, store_serves = AclFilterMode.from_env(), access_status.store_serves_scope_filter()
        if body.mode == "scopes" and (found := access_status.blockers(default, store_serves=store_serves)):
            raise HTTPException(status_code=HttpStatusCode.CONFLICT.value, detail={"error": "not_switchable", "blockers": found})
        # The app document is the one record of the mode: the serving plan reads it (`currency.switched_connectors`). The switched mode and the
        # unsafe mark go in one write, so no reader sees `scopes` trusted from a pass that started before the switch.
        fields = switch_fields(body.mode)
        if not await graph_provider.update_node(connector_id, CollectionNames.APPS.value, fields):
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This connector"))
        logger.info("audit: permission filter of connector %s set from %s to %s by user %s",
                    connector_id, chosen_mode(app), body.mode, request.state.user.get("userId"))
        return access_status.filter_state({**app, **fields}, default, store_serves=store_serves)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=action_failed("change this connector's permission filter")
        ) from e
