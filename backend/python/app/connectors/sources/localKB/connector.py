"""
Knowledge Base Connector

Per-KB connector instance. Each knowledge base is an independent `apps` document in
the graph, and gets its own `KnowledgeBaseConnector` runtime instance keyed by its
unique KB app ID. Sync methods are no-ops since KBs are local storage.
"""

import asyncio
from logging import Logger
from typing import TYPE_CHECKING, Dict, List, Optional

import aiohttp
from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    AppGroups,
    Connectors,
    OriginTypes,
    PermissionModel,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import DefaultEndpoints, config_node_constants
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.error.stream_errors import to_internal_service_error
from app.connectors.core.interfaces.connector.apps import App
from app.connectors.core.registry.connector_builder import (
    ConnectorBuilder,
    ConnectorScope,
    SyncStrategy,
)
from app.connectors.core.registry.filters import FilterOptionsResponse
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.models.entities import Record
from app.services.storage_documents import StorageDocuments, StorageUploadError
from app.utils.api_call import make_api_call
from app.utils.content_tag import SERVED_VERSION_TIMEOUT_SECONDS
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.jwt import generate_jwt
from app.utils.storage_download import is_signed_url_reply
from app.utils.http_client_events import aiohttp_tracing

if TYPE_CHECKING:
    from app.services.storage_documents import StorageDocumentInfo
    from app.utils.byte_range import ByteRange

KB_CONNECTOR_NAME = "Collections"
_STORAGE_UNREADABLE = (
    "PipesHub could not read this file from its storage service. "
    "Please try again, or contact your administrator if this persists."
)

class KBApp(App):
    """App class for Knowledge Base connector"""

    def __init__(self, connector_id: str) -> None:
        super().__init__(Connectors.KNOWLEDGE_BASE, AppGroups.LOCAL_STORAGE, connector_id)


@ConnectorBuilder(KB_CONNECTOR_NAME)\
    .in_group("Local Storage")\
    .with_supported_auth_types("NONE")\
    .with_description("Local knowledge base for organizing and managing documents")\
    .with_categories(["Knowledge Management", "Storage"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_permission_model(PermissionModel.APP_LEVEL)\
    .configure(lambda builder: builder
        .with_sync_strategies([SyncStrategy.MANUAL])\
        .with_scheduled_config(False, 0)\
        .with_sync_support(True)
        .with_agent_support(True)
        .with_hide_connector(True)
    )\
    .build_decorator()


class KnowledgeBaseConnector(BaseConnector):
    """
    Knowledge Base connector for a single KB app instance.

    One instance is created per KB (identified by connector_id = KB app _key).
    Since KBs are local storage, sync methods are no-ops.
    """

    # Every user gets a KB, so one processor (and producer) per KB does not scale;
    # the processor holds only org-level state, so the org's KBs share one.
    shares_org_processor = True

    def __init__(
        self,
        logger: Logger,
        data_entities_processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
    ) -> None:
        super().__init__(
            KBApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
        self.connector_name = Connectors.KNOWLEDGE_BASE

        # KB connector doesn't need to maintain KB service instance
        # The existing KB router and service continue to work independently
        # This connector is mainly for registration in the connector factory

    async def init(self) -> bool:
        """Initialize the KB connector"""
        try:
            # KB connector doesn't need external configuration
            # It's always available for local storage
            self.logger.info("✅ Knowledge Base connector initialized (local storage)")
            return True
        except Exception as e:
            self.logger.error(f"❌ Failed to initialize KB connector: {e}")
            return False

    async def test_connection_and_access(self) -> bool:
        """Test connection - always returns True for local KB"""
        # KB is local storage, so connection is always available
        return True

    async def get_signed_url(self, record: Record) -> Optional[str]:
        """
        Get signed URL for a KB record.

        KB records are stored in the storage service. This method calls the storage
        service to get a pre-signed URL for downloading the file.
        """
        try:
            # Only KB records with UPLOAD origin are stored in storage service
            if record.origin != OriginTypes.UPLOAD:
                self.logger.warning(
                    f"Record {record.id} is not an uploaded record (origin: {record.origin})"
                )
                return None

            if not record.external_record_id:
                self.logger.warning(f"Record {record.id} has no externalRecordId")
                return None

            # Get storage endpoint and JWT secret from config
            endpoints = await self.config_service.get_config(
                config_node_constants.ENDPOINTS.value
            )
            storage_url = endpoints.get("storage", {}).get(
                "endpoint", DefaultEndpoints.STORAGE_ENDPOINT.value
            )

            # Create a scoped JWT token for storage service authentication
            jwt_payload = {
                "orgId": record.org_id,
                "scopes": ["storage:token"],
            }
            storage_token = await generate_jwt(self.config_service, jwt_payload)

            # Call storage service to get the signed URL
            download_endpoint = f"{storage_url}/api/v1/document/internal/{record.external_record_id}/download"

            async with aiohttp.ClientSession(**aiohttp_tracing("storage")) as session:
                async with session.get(
                    download_endpoint,
                    headers={"Authorization": f"Bearer {storage_token}"}
                ) as response:
                    if response.status == HttpStatusCode.OK.value:
                        # Cloud storage answers with {signedUrl}; local storage with the file itself
                        if is_signed_url_reply(response.headers):
                            # Cloud storage: response contains signed URL
                            data = await response.json()
                            signed_url = data.get("signedUrl")
                            if signed_url:
                                return signed_url
                            else:
                                self.logger.error(f"No signedUrl in storage service response for record {record.id}")
                                return None
                        else:
                            # Local storage: the endpoint serves the file directly
                            # Return None to indicate we need to handle this differently in stream_record
                            self.logger.debug(f"Local storage detected for record {record.id}, will stream with auth")
                            return None
                    else:
                        error_text = await response.text()
                        self.logger.error(
                            f"Storage service returned {response.status} for record {record.id}: {error_text}"
                        )
                        return None
        except SecretUnavailable:
            raise
        except Exception as e:
            self.logger.error(f"Failed to get signed URL for record {record.id}: {e}", exc_info=True)
            return None

    async def served_version(self, record: Record) -> "StorageDocumentInfo | None":
        """The storage service's verified answer about the document ``stream_record`` would serve.

        None wherever ``stream_record`` would refuse, and on any failure or timeout: a missing answer
        means no validator, and the body path then runs as it always did.
        """
        if record.origin != OriginTypes.UPLOAD or not record.external_record_id:
            return None
        try:
            return await asyncio.wait_for(
                StorageDocuments(self.config_service, self.logger).info(
                    record.org_id, record.external_record_id, verify=True
                ),
                timeout=SERVED_VERSION_TIMEOUT_SECONDS,
            )
        except Exception as e:  # total on purpose: the validator is an optimisation
            self.logger.debug("served_version unavailable (%s)", type(e).__name__)
            return None

    async def stream_record_bound(
        self, record: Record, info: "StorageDocumentInfo", byte_range: "ByteRange | None" = None
    ) -> StreamingResponse:
        """Stream the object ``info`` verified, bound to its version: the whole body, or one range of it.

        The body is read in chunks, so memory does not grow with the file. Raises ``BoundReadChanged`` when the
        object is another one now (the route then reads it again) and ``BoundReadOutOfRange`` for a range past
        its end.
        """
        if record.origin != OriginTypes.UPLOAD:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail=f"Cannot stream record with origin {record.origin}. Only uploaded records can be streamed.",
            )
        if not record.external_record_id:
            raise HTTPException(
                status_code=HttpStatusCode.NOT_FOUND.value, detail="Record has no externalRecordId"
            )
        try:
            read = await StorageDocuments(self.config_service, self.logger).open_bound(
                record.org_id, record.external_record_id, info, byte_range=byte_range
            )
        except StorageUploadError as e:
            self.logger.error("Failed to open a bound read for record %s: %s", record.id, e)
            raise HTTPException(status_code=HttpStatusCode.BAD_GATEWAY.value, detail=_STORAGE_UNREADABLE) from e
        try:
            headers: dict[str, str] = {}
            if read.content_length is not None:
                headers["Content-Length"] = str(read.content_length)
            if read.status == 206 and read.content_range:
                headers["Content-Range"] = read.content_range
            # The body generator closes the read once it runs; the background task covers a body that never starts
            # (a client that left between the headers and the first chunk). ``close`` is idempotent.
            return StreamingResponse(
                read.chunks(),
                status_code=read.status,
                media_type=record.mime_type if record.mime_type else "application/octet-stream",
                headers=headers,
                background=BackgroundTask(read.close),
            )
        except BaseException:
            await read.close()
            raise

    async def stream_record(
        self, record: Record, user_id: Optional[str] = None, convertTo: Optional[str] = None
    ) -> Response:
        """
        Stream a record from KB.

        KB records are stored in the storage service. This method fetches the buffer
        from the storage service and returns it as a response.
        """
        try:
            # Only KB records with UPLOAD origin are stored in storage service
            if record.origin != OriginTypes.UPLOAD:
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail=f"Cannot stream record with origin {record.origin}. Only uploaded records can be streamed."
                )

            if not record.external_record_id:
                raise HTTPException(
                    status_code=HttpStatusCode.NOT_FOUND.value,
                    detail="Record has no externalRecordId"
                )

            # Get storage endpoint from config
            endpoints = await self.config_service.get_config(
                config_node_constants.ENDPOINTS.value
            )
            storage_url = endpoints.get("storage", {}).get(
                "endpoint", DefaultEndpoints.STORAGE_ENDPOINT.value
            )

            # Build the buffer endpoint
            buffer_url = f"{storage_url}/api/v1/document/internal/{record.external_record_id}/buffer"

            # Create a scoped JWT token for storage service authentication
            jwt_payload = {
                "orgId": record.org_id,
                "scopes": ["storage:token"],
            }
            storage_token = await generate_jwt(self.config_service, jwt_payload)

            # Fetch the buffer from storage service
            response = await make_api_call(route=buffer_url, token=storage_token)

            # Extract buffer content
            payload = response.get("data") if isinstance(response, dict) else None
            if payload is None:
                self.logger.error(
                    f"Storage service returned no buffer for record {record.id}"
                )
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_GATEWAY.value,
                    detail=_STORAGE_UNREADABLE,
                )
            if isinstance(payload, dict):
                data = payload.get("data")
                buffer = bytes(data) if isinstance(data, list) else data
            else:
                buffer = payload

            return Response(content=buffer or b'', media_type=record.mime_type if record.mime_type else "application/octet-stream")

        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Failed to stream record {record.id}: {e}", exc_info=True)
            # The upstream is PipesHub's own storage service, not a third party: a 401
            # there is a deployment fault, and telling the user to reconnect a connector
            # would point them at something they cannot fix.
            raise to_internal_service_error(e) from e

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A Collection has no source to re-read: its files arrive and leave only
        through its own upload and delete routes, so a full sync sees none of them
        and must unlink none, and a retry would see no more."""
        return FullSyncCoverage(lists_everything=False)

    async def run_sync(self) -> None:
        """No-op for KB connector - KBs are local storage"""
        self.logger.debug("KB connector sync skipped (local storage)")
        return

    async def run_incremental_sync(self) -> None:
        """No-op for KB connector - KBs are local storage"""
        self.logger.debug("KB connector incremental sync skipped (local storage)")
        return

    def handle_webhook_notification(self, notification: Dict) -> None:
        """KB connector doesn't support webhooks"""
        self.logger.debug("KB connector webhook notification ignored (not supported)")
        return

    async def cleanup(self) -> None:
        """Cleanup resources"""
        # KB connector doesn't maintain state, so cleanup is a no-op
        self.logger.info("✅ Knowledge Base connector cleanup completed")

    async def reindex_records(self, record_results: List[Record]) -> None:
        """Reindex KB records by publishing them to the indexing service."""
        # Exclude folders — they can't be indexed
        file_records = [r for r in record_results if r.mime_type not in FOLDER_MIME_TYPES]
        self.logger.debug(
            f"Reindexing {len(file_records)} KB records "
            f"({len(record_results) - len(file_records)} folders excluded)"
        )
        await self.data_entities_processor.reindex_existing_records(file_records)

    @classmethod
    async def create_connector(
        cls,
        logger: Logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        data_entities_processor,
        **kwargs,
    ) -> "KnowledgeBaseConnector":
        """Factory method to create a KnowledgeBaseConnector instance"""
        return KnowledgeBaseConnector(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> FilterOptionsResponse:
        """KB connector does not support dynamic filter options"""
        # KBs don't have external sources to filter, so return empty
        from app.connectors.core.registry.filters import (
            FilterOptionsResponse,
        )
        return FilterOptionsResponse(
            success=True,
            options=[],
            page=page,
            limit=limit,
            has_more=False
        )
