import asyncio
import uuid
from logging import Logger
from typing import TYPE_CHECKING, AsyncGenerator, Dict, List, Optional, Sequence, Tuple

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    PermissionModel,
    Connectors,
    ExtensionTypes,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.constants import IconPaths
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
    oauth_app_not_linked_error,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
from app.connectors.core.registry.auth_builder import AuthType, OAuthScopeConfig
from app.connectors.core.registry.connector_builder import (
    AuthBuilder,
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.constants import CONNECTOR_EMAIL_IDENTITY_INFO
from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterOperator,
    FilterOption,
    FilterOptionsResponse,
    FilterType,
    IndexingFilterKey,
    OptionSourceType,
    SyncFilterKey,
    load_connector_filters,
)
from app.connectors.sources.google.common.apps import GoogleDriveApp
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.google.common.connector_google_exceptions import (
    GoogleDriveError,
)
from app.connectors.core.base.sync_point.checkpoint_hold import MAX_HELD_RUNS, hold_again, released
from app.connectors.sources.google.drive.utils.drive_returned import (
    LISTED_IN_FOLDER,
    listed_in_folder,
    not_live_in,
    place_unconfirmed,
    read_returned,
    returns_unconfirmed,
)
from app.connectors.sources.google.drive.utils.drive_run_report import (
    DriveRunReport,
    message_for_connection_failure,
)
from app.connectors.sources.google.drive.utils.folder_removal import remove_folder_confirming_contents
from app.connectors.sources.google.drive.utils.native_revisions import native_content_changed
from app.connectors.sources.google.common.datasource_refresh import (
    refresh_google_datasource_credentials,
)
from app.connectors.core.base.source_metadata import (
    HELD_DRIVE_METADATA,
    DriveMetadata,
    apply_source_metadata,
    held_metadata,
    source_metadata,
)
from app.connectors.sources.google.common.drive_file_fields import (
    DRIVE_DRIVES_LIST_FIELDS,
    DRIVE_PERSONAL_SYNC_CHANGES_LIST_FIELDS,
    DRIVE_PERSONAL_SYNC_FILE_RESOURCE_FIELDS,
    DRIVE_PERSONAL_SYNC_FILES_LIST_FIELDS,
)
from app.connectors.sources.google.common.drive_people import drive_file_people, drive_shared_with, set_drive_people
from app.connectors.sources.google.drive.utils.drive_export import (
    GoogleExportStreamer,
    drive_http_reasons,
    stream_media_request,
)
from app.connectors.sources.google.drive.utils.drive_filters import (
    parse_drive_datetime,
    passes_date_filters,
    passes_extension_filter,
)
from app.connectors.sources.google.drive.utils.drive_full_sync_reconciler import (
    FullSyncLedger,
    delete_shared_drive_records,
    incomplete_run_error,
    keep_failed_items_linked,
    reconcile_unseen_records,
)
from app.connectors.sources.google.drive.utils.drive_mime import (
    DriveNativeKind,
    classify_drive_mime,
    download_filename,
    drive_content_changed,
    export_extension_for,
    export_mime_for,
    is_not_exportable,
    permission_for_shared_drive,
    resolve_extension,
    shared_for_indexing,
)
from app.connectors.sources.google.drive.utils.drive_pagination import (
    DrivePageWalk,
    iter_drive_pages,
)
from app.connectors.sources.google.drive.utils.drive_shortcuts import (
    is_shortcut_mime,
    materialize_drive_shortcuts,
    shortcut_target,
)
from app.connectors.sources.google.drive.utils.folder_filter_utils import (
    LISTING_ERRORS,
    UnlistedScope,
    ANCESTOR_FETCH_CONCURRENCY,
    HELD_FILTER_FOLDERS,
    MAX_UNRECOGNISED_403_RUNS,
    PLACEHOLDER_SWEEP_SAFETY_MAX,
    FolderFailureRuns,
    SharedFolderWalkHolds,
    build_tracked_folder_ids,
    drive_error_reasons,
    fetch_ancestor_metadata,
    fetch_folder_children,
    has_entered_scope,
    has_exited_scope,
    is_permission_denied_403,
    is_retryable_403,
    is_unrecognised_403,
    pass_folder_filter,
    settle_ancestor_level,
    adopt_shortcut_seed_target,
    probe_can_list_children,
    seeds_with_new_parent,
    sharing_refused,
)
from app.connectors.sources.google.drive.utils.id_queue import (
    finish_when_stopped,
    read_id_queue,
    save_when_stopped,
    write_id_queue,
)
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.models.entities import (
    AppUser,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import in_connector_trash
from app.sources.client.google.google import GOOGLE_HTTP_TIMEOUT_SECONDS, GoogleClient
from app.sources.client.google.send_safe_http import install_send_safe_http
from app.sources.external.google.drive.drive import GoogleDriveDataSource
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    is_source_outage,
    map_source_status,
    not_downloadable,
    to_stream_error,
)
from app.utils.error_class import error_text, log_skipped_part
from app.utils.pdf_stream_conversion import libreoffice_to_pdf, safe_conversion_input
from app.utils.temp_sweep import CONVERSION_PREFIX, owned_mkdtemp, remove_owned
from app.utils.streaming import create_stream_record_response
from app.utils.time_conversion import get_epoch_timestamp_in_ms, parse_timestamp

if TYPE_CHECKING:
    from app.connectors.core.thread_pool import ThreadPoolLease

# Maximum concurrent borrows from the shared connector thread pool.
_DRIVE_INDIVIDUAL_MAX_CONCURRENCY = 4

# Bytes fetched per MediaIoBaseDownload.next_chunk() call. The library default is
# 100 MB, which buffers a whole slice in memory before any of it reaches the
# client and keeps one executor thread busy for that entire transfer.
_DRIVE_DOWNLOAD_CHUNK_SIZE = 4 * 1024 * 1024

PERSONAL_DRIVE_SYNC_POINT_KEY = "personal_drive"
MEMBER_DRIVES_SYNC_POINT_KEY = "member_shared_drives"
# Per feed, on a key of its own: the items of a folder that entered the selection which could not be read, as
# "fileId:driveId". The feed does not list the folder's contents again, so each is read again by id, in turn,
# MAX_CHILDREN_READ_AGAIN a run, until Drive answers for it.
UNREAD_CHILDREN_SYNC_POINT_PREFIX = "unread_children_"
MAX_CHILDREN_READ_AGAIN = 500
# On a feed's checkpoint: how many runs in a row Drive refused it, per item on that list. At
# MAX_UNRECOGNISED_403_RUNS it leaves the list. Rate limits and outages never count.
REFUSED_READS = "refused_reads"
_DRIVE_LIST_PAGE_SIZE = 1000
_MEMBERSHIP_REQUIRED = "teamDriveMembershipRequired"


@ConnectorBuilder("Drive")\
    .in_group("Google Workspace")\
    .with_description("Sync files and folders from Google Drive")\
    .with_categories(["Storage"])\
    .with_scopes([ConnectorScope.PERSONAL.value])\
    .with_resilience_config(
        # The vendor's quota is the org's shared budget (app.services.rate_budget.families), which this policy
        # takes from; the rate is this process's own cap when that budget is unreachable. Retries stay the
        # connector's own (max_retries 0), as before.
        rate_limit=100,
        max_retries=0,
    )\
    .with_permission_model(PermissionModel.APP_LEVEL)\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name="Drive",
            authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
            token_url="https://oauth2.googleapis.com/token",
            redirect_uri="connectors/oauth/callback/Drive",
            scopes=OAuthScopeConfig(
                personal_sync=[
                    "https://www.googleapis.com/auth/drive.readonly",
                ],
                team_sync=[],
                agent=[]
            ),
            fields=[
                CommonFields.client_id("Google Cloud Console"),
                CommonFields.client_secret("Google Cloud Console")
            ],
            icon_path=IconPaths.connector_icon(Connectors.GOOGLE_DRIVE.value),
            app_group="Google Workspace",
            app_description="OAuth application for accessing Google Drive API and related Google Workspace services",
            app_categories=["Storage"],
            additional_params={
                "access_type": "offline",
                "prompt": "consent",
                "include_granted_scopes": "true"
            }
        )
    ])\
    .with_info(CONNECTOR_EMAIL_IDENTITY_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.GOOGLE_DRIVE.value))
        .with_realtime_support(True)
        .add_documentation_link(DocumentationLink(
            "Google Drive API Setup",
            "https://developers.google.com/workspace/guides/auth-overview",
            "setup"
        ))
        .add_documentation_link(DocumentationLink(
            'Pipeshub Documentation',
            'https://docs.pipeshub.com/connectors/google-workspace/drive/drive',
            'pipeshub'
        ))
        .add_filter_field(FilterField(
            name=SyncFilterKey.FOLDER_IDS.value,
            display_name="Folder IDs",
            filter_type=FilterType.LIST,
            category=FilterCategory.SYNC,
            description=(
                """
                To find a folder ID: Open the folder in Google Drive. The folder ID is the last segment of the URL: 
                `drive.google.com/drive/folders/<FOLDER_ID>`.
                """),
            option_source_type=OptionSourceType.MANUAL,
            allowed_operators=[FilterOperator.IN],
        ))
        .add_filter_field(CommonFields.modified_date_filter("Filter files and folders by modification date."))
        .add_filter_field(CommonFields.created_date_filter("Filter files and folders by creation date."))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        # .add_filter_field(CommonFields.file_extension_filter())
        .add_filter_field(FilterField(
            name="file_extensions",
            display_name="Sync Files with Extensions",
            filter_type=FilterType.MULTISELECT,
            category=FilterCategory.SYNC,
            description="Sync files with specific extensions",
            option_source_type=OptionSourceType.STATIC,
            options=[
                FilterOption(id=MimeTypes.GOOGLE_DOCS.value, label="google docs"),
                FilterOption(id=MimeTypes.GOOGLE_SHEETS.value, label="google sheets"),
                FilterOption(id=MimeTypes.GOOGLE_SLIDES.value, label="google slides"),
            ] + [
                FilterOption(id=ext.value, label=f".{ext.value}")
                for ext in ExtensionTypes
            ]
        ))
        .add_filter_field(FilterField(
            name="shared",
            display_name="Index Shared Items",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of shared items",
            default_value=True
        ))
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(True)
    )\
    .build_decorator()
class GoogleDriveIndividualConnector(BaseConnector):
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
            GoogleDriveApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

        def _create_sync_point(sync_data_point_type: SyncDataPointType) -> SyncPoint:
            return SyncPoint(
                connector_id=self.connector_id,
                org_id=self.data_entities_processor.org_id,
                sync_data_point_type=sync_data_point_type,
                data_store_provider=self.data_store_provider
            )

        # Initialize sync points
        self.drive_delta_sync_point = _create_sync_point(SyncDataPointType.RECORDS)
        self.connector_id = connector_id

        # Batch processing configuration
        self.batch_size = 100

        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()

        # Folder-scope filter state, rebuilt per sync run in run_sync().
        # Empty _tracked_folder_ids means no folder filter, so everything syncs.
        self._folder_seed_ids: set = set()
        self._tracked_folder_ids: set = set()
        # Per folder, this run: its sharing, None when it cannot be read.
        self._parent_grant_cache: dict[str, list[dict] | None] = {}
        self._blocked_folder_ids: set = set()
        # Selected folders this account cannot see at all: a wrong ID, deleted, or not shared.
        self._unseen_folder_ids: set = set()
        self._unlisted_scope = UnlistedScope()
        self._reading_feed = False

        # Google Drive client and data source (initialized in init())
        self.google_client: Optional[GoogleClient] = None
        self.drive_data_source: Optional[GoogleDriveDataSource] = None
        self.config: Optional[Dict] = None
        # Serializes credential refresh so concurrent callers can't swap the client's
        # credentials out from under each other.
        self._datasource_refresh_lock = asyncio.Lock()
        self._sync_ledger = FullSyncLedger()
        self._member_drive_ids: set[str] = set()
        self._unread_children: set[str] = set()
        self._refused_children: set[str] = set()  # of those, the ones Drive refused
        self._shortcut_cache: dict[str, dict] = {}
        self._stream_service = None
        self._stream_data_source: GoogleDriveDataSource | None = None

        # Acquired in init(), once the factory has injected the shared pool.
        self._drive_executor: ThreadPoolLease | None = None

    async def init(self) -> bool:
        """Initialize the Google Drive connector with credentials and services."""
        try:
            self._drive_executor = self._thread_lease(_DRIVE_INDIVIDUAL_MAX_CONCURRENCY)

            # Load connector config
            config = await self.config_service.get_config(
                f"/services/connectors/{self.connector_id}/config"
            )
            if not config:
                self.logger.error("Google Drive config not found")
                return False

            self.config = {"credentials": config}

            auth_config = config.get("auth") or {}
            oauth_config_id = auth_config.get("oauthConfigId")

            if not oauth_config_id:
                self.logger.error(
                    "Google Drive has no oauthConfigId in its auth config; it reads its "
                    "client ID and secret only from a linked OAuth app."
                )
                raise oauth_app_not_linked_error()

            oauth_config = await self._fetch_oauth_config_by_id(
                oauth_config_id=oauth_config_id,
                connector_type=Connectors.GOOGLE_DRIVE.value,
                auth_config=auth_config,
            )

            if not oauth_config:
                self.logger.error("OAuth config not found for Google Drive connector.")
                return False

            oauth_config_data = oauth_config.get("config", {})

            client_id = oauth_config_data.get("clientId")
            client_secret = oauth_config_data.get("clientSecret")

            if not all((client_id, client_secret)):
                self.logger.error(
                    "Incomplete Google Drive config. Ensure clientId and clientSecret are configured."
                )
                raise ValueError(
                    "Incomplete Google Drive credentials. Ensure clientId and clientSecret are configured."
                )

            # Extract credentials (tokens)
            credentials_data = config.get("credentials", {})
            access_token = credentials_data.get("access_token")
            refresh_token = credentials_data.get("refresh_token")

            if not access_token and not refresh_token:
                self.logger.warning(
                    "No access token or refresh token found. Connector may need OAuth flow completion."
                )

            # Initialize Google Client using build_from_services
            # This will handle token management and credential refresh automatically
            try:
                self.google_client = await GoogleClient.build_from_services(
                    service_name="drive",
                    logger=self.logger,
                    config_service=self.config_service,
                    is_individual=True,  # This is an individual connector
                    version="v3",
                    connector_instance_id=self.connector_id
                )

                # Create Google Drive Data Source from the client
                self.drive_data_source = self._with_metadata(GoogleDriveDataSource(
                    self.google_client.get_client(),
                    executor=self._drive_executor,
                    resilience=self.resilience,
                ))

                self.logger.info(
                    "✅ Google Drive client and data source initialized successfully"
                )
            except Exception as e:
                self.logger.error(
                    f"❌ Failed to initialize Google Drive client: {e}",
                    exc_info=True
                )
                raise ValueError(f"Failed to initialize Google Drive client: {e}") from e

            self.logger.info("✅ Google Drive connector initialized successfully")
            return True

        except ConnectorInitError:
            raise
        except Exception as ex:
            self.logger.error(f"❌ Error initializing Google Drive connector: {ex}", exc_info=True)
            raise

    async def _get_fresh_datasource(self) -> None:
        """
        Ensure drive_data_source has ALWAYS-FRESH OAuth credentials.

        Creates a new Credentials object when credentials change.
        After calling this, use self.drive_data_source directly.

        The datasource wraps a Google client by reference, so replacing
        the client's credentials automatically updates the datasource.
        """

        if not self.google_client or not self.drive_data_source:
            raise GoogleDriveError("Google client or drive data source not initialized. Call init() first.")

        async with self._datasource_refresh_lock:
            await refresh_google_datasource_credentials(
                google_client=self.google_client,
                data_source=self.drive_data_source,
                config_service=self.config_service,
                connector_id=self.connector_id,
                logger=self.logger,
                service_name="Drive"
            )

    async def _fresh_drive_data_source(self) -> GoogleDriveDataSource:
        """Refresh credentials and hand back the datasource, as a provider callable."""
        await self._get_fresh_datasource()
        return self.drive_data_source

    async def _process_drive_item(
        self,
        metadata: dict,
        user_id: str,
        user_email: str,
        drive_id: str,
        *,
        bypass_folder_filter: bool = False,
        permission_type: PermissionType = PermissionType.OWNER,
        sharing_optional: bool = False,
    ) -> Optional[RecordUpdate]:
        """
        Process a single Google Drive file and detect changes.

        ``sharing_optional``: a sharing read that fails leaves the shares unknown (stored ones kept) instead of
        failing the item. A reindex sets it: it has no checkpoint to hold, so a failed item would be requeued at
        its stored revision and a changed one would never be written.

        Args:
            metadata: Google Drive file metadata dictionary
            user_id: The user's account ID
            user_email: The user's email
            drive_id: The drive ID
            bypass_folder_filter: Skip the folder-scope check. Only the placeholder
                sweep sets this: the ancestors it backfills are by definition
                outside the tracked subtree and would otherwise be rejected.
            permission_type: Access level to record for user_email on this item.
                Defaults to OWNER (My Drive); callers seeding items the user does
                not own (e.g. sharedWithMe) must pass the correct grant.

        Returns:
            RecordUpdate object or None if entry should be skipped
        """
        try:

            file_id = metadata.get("id")
            if not file_id:
                return None

            # Apply Folder Filter
            if not bypass_folder_filter and not pass_folder_filter(metadata, self._tracked_folder_ids):
                self.logger.debug(f"Skipping item {metadata.get('name', 'unknown')} (ID: {file_id}) due to folder filter.")
                return None  # Skip this item

            # Apply Date Filters
            if not self._pass_date_filters(metadata):
                self.logger.debug(f"Skipping item {metadata.get('name', 'unknown')} (ID: {file_id}) due to date filters.")
                return None  # Skip this item

            # Apply Extension Filters
            if not self._pass_extension_filter(metadata):
                self.logger.debug(f"Skipping item {metadata.get('name', 'unknown')} (ID: {file_id}) due to extension filters.")
                return None  # Skip this item

            org_id = self.data_entities_processor.org_id

            existing_record = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, file_id
            )
            if returns_unconfirmed(existing_record, metadata) or place_unconfirmed(existing_record, metadata):
                now = await read_returned(self.drive_data_source, metadata, DRIVE_PERSONAL_SYNC_FILE_RESOURCE_FIELDS)
                return now and await self._process_drive_item(
                    now, user_id, user_email, drive_id, bypass_folder_filter=bypass_folder_filter,
                    permission_type=permission_type, sharing_optional=sharing_optional,
                )

            # Detect changes
            is_new = existing_record is None
            is_updated = False
            metadata_changed = False
            content_changed = False
            permissions_changed = False

            if existing_record:
                if existing_record.record_name != metadata.get("name", "Untitled"):
                    metadata_changed = True
                    is_updated = True

                if drive_content_changed(existing_record, metadata):
                    is_updated = True
                    content_changed = await self._content_changed(existing_record, metadata, self.drive_data_source)
                    # A native file's version also moves on a sharing change. With no new content it is
                    # still written, as a rename is: a full sync unlinks every record it does not write,
                    # and only the metadata path stores the new version without re-indexing the file.
                    metadata_changed = metadata_changed or not content_changed

                if existing_record and drive_id != existing_record.external_record_group_id:
                    is_updated = True
                    metadata_changed = True

                parent_external_record_id = (metadata.get("parents") or [None])[0]
                if existing_record and parent_external_record_id != existing_record.parent_external_record_id:
                    is_updated = True
                    metadata_changed = True

            # Determine if it's a file or folder
            mime_type = metadata.get("mimeType", "")
            is_file = mime_type != MimeTypes.GOOGLE_DRIVE_FOLDER.value
            is_shared = shared_for_indexing(metadata)

            # Get timestamps
            created_time = metadata.get("createdTime")
            modified_time = metadata.get("modifiedTime")
            timestamp_ms = get_epoch_timestamp_in_ms()
            source_created_at = int(parse_timestamp(created_time)) if created_time else timestamp_ms
            source_updated_at = int(parse_timestamp(modified_time)) if modified_time else timestamp_ms

            file_extension = resolve_extension(metadata)

            parent_external_record_id = (metadata.get("parents") or [None])[0]

            # Drive omits `permissions` when this user cannot see the file's sharing.
            grants = metadata.get("permissions") if "permissions" in metadata else None
            people = drive_file_people(metadata, grants)
            # Create FileRecord directly
            file_record = FileRecord(
                id=existing_record.id if existing_record else str(uuid.uuid4()),
                org_id=org_id,
                record_name=str(metadata.get("name", "Untitled")),
                record_type=RecordType.FILE,
                record_group_type=RecordGroupType.DRIVE.value,
                external_record_group_id=drive_id,
                external_record_id=str(file_id),
                external_revision_id=metadata.get("headRevisionId") or metadata.get("version", None),
                parent_external_record_id=parent_external_record_id if parent_external_record_id != drive_id else None,
                parent_record_type=RecordType.FILE if parent_external_record_id != drive_id else None,
                version=0 if is_new else existing_record.version + (1 if content_changed else 0),
                origin=OriginTypes.CONNECTOR.value,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                created_at=timestamp_ms,
                updated_at=timestamp_ms,
                source_created_at=source_created_at,
                source_updated_at=source_updated_at,
                weburl=metadata.get("webViewLink", None),
                # Every folder is written as text/directory, not Google's own folder type.
                mime_type=MimeTypes.FOLDER.value if not is_file else (mime_type or MimeTypes.UNKNOWN.value),
                is_file=is_file,
                size_in_bytes=int(metadata.get("size", 0) or 0),
                extension=file_extension,
                path=metadata.get("path", None),
                etag=metadata.get("etag", None),
                ctag=metadata.get("ctag", None),
                quick_xor_hash=metadata.get("quickXorHash", None),
                crc32_hash=metadata.get("crc32Hash", None),
                sha1_hash=metadata.get("sha1Checksum", None),
                sha256_hash=metadata.get("sha256Checksum", None),
                md5_hash=metadata.get("md5Checksum", None),
                is_shared=is_shared,
            )
            held = held_metadata(existing_record)
            if apply_source_metadata(file_record, existing_record, self._drive_metadata.fields_for(metadata, held)):
                is_updated = True
                metadata_changed = True

            try:
                if metadata.get("driveId"):
                    # Drive leaves `permissions` off shared-drive items; their own list says which grants were
                    # made on them, and carries the addresses Drive hid from the owner and the last modifier.
                    item_grants = await self._item_grants(metadata)
                    if item_grants is not None:
                        people = drive_file_people(metadata, item_grants)
                        file_record.shared_with = drive_shared_with(
                            item_grants, owner_ids=set(), parent_grants=None, has_details=True
                        )
                elif grants is not None:
                    file_record.shared_with = await self._shared_with(metadata, grants, people.owners)
            except Exception as e:
                if not sharing_optional:
                    raise
                detail = type(e).__name__
                if isinstance(e, HttpError):
                    detail = f"HTTP {e.resp.status} {', '.join(sorted(drive_error_reasons(e)))}".rstrip()
                self.logger.info(f"Sharing of file {file_id} not read ({detail}); its stored shares are kept")
                file_record.shared_with = None
            set_drive_people(file_record, people)

            if existing_record and not content_changed:
                self.logger.debug(f"No content change for file {file_record.record_name} setting indexing status as prev value")
                file_record.parsing_status = existing_record.parsing_status
                file_record.indexing_status = existing_record.indexing_status
                file_record.extraction_status = existing_record.extraction_status

            # The drive inherits the app. A file inherits its folder, or the drive.
            new_permissions: list[Permission] = []
            file_record.rewrite_permissions = True

            # Compare permissions
            old_permissions = []

            if in_connector_trash(existing_record):
                is_new, is_updated = True, False

            return RecordUpdate(
                record=file_record,
                is_new=is_new,
                is_updated=is_updated,
                is_deleted=False,
                metadata_changed=metadata_changed,
                content_changed=content_changed,
                permissions_changed=permissions_changed,
                old_permissions=old_permissions,
                new_permissions=new_permissions,
                external_record_id=file_id
            )

        except Exception as ex:
            log_skipped_part(self.logger, ex, f"Error processing Google Drive file {metadata.get('id', 'unknown')}: {ex}")
            self._sync_ledger.fail_item(metadata.get("id"))
            if metadata.get(LISTED_IN_FOLDER):
                self._note_unread_child(f"{metadata.get('id')}:{metadata.get('driveId') or ''}", ex)
            return None

    async def _shared_with(self, metadata: dict, grants: list[dict], owners: list) -> list | None:
        """The people a My Drive file was shared with directly; None when that cannot be told."""
        # Decided by the owner only: a reader's view of the folder may differ from the owner's.
        if not metadata.get("ownedByMe"):
            return None
        parent_id = (metadata.get("parents") or [None])[0]
        if metadata.get("inheritedPermissionsDisabled") or not parent_id:
            # A limited-access item inherits nothing: every grant it lists was made on it.
            parent_grants: list[dict] | None = []
        else:
            parent_grants = await self._parent_grants(parent_id)
        return drive_shared_with(
            grants,
            owner_ids={o.source_id for o in owners if o.source_id},
            parent_grants=parent_grants,
            has_details=False,
        )

    async def _item_grants(self, metadata: dict) -> list[dict] | None:
        """A shared-drive item's whole permission list with its details; None when it cannot be read whole."""
        # Viewers and Commenters cannot read detailed permissions; anyone who can edit or share the item can, a
        # Content manager included where only Managers may share folders. Anyone else would spend a call on nothing.
        capabilities = metadata.get("capabilities") or {}
        if not (capabilities.get("canShare") or capabilities.get("canEdit")):
            return None
        file_id = str(metadata.get("id"))
        grants: list[dict] = []
        walk = DrivePageWalk()
        try:
            async for page in iter_drive_pages(
                self.drive_data_source.permissions_list,
                {"fileId": file_id, "supportsAllDrives": True, "pageSize": 100,
                 "fields": "nextPageToken, permissions(id, type, role, emailAddress, displayName, deleted, view, "
                           "permissionDetails)"},
                "permissions", self.logger, walk,
            ):
                grants.extend(page)
        except HttpError as e:
            if not sharing_refused(e):
                # Not an answer: the item fails, so its checkpoint holds and it is read again.
                raise
            self.logger.debug(f"Sharing of file {file_id} not readable: {e}")
            return None
        # A reader who cannot see sharing gets an empty list, and a list without details cannot tell direct grants.
        if walk.incomplete or not any(g.get("permissionDetails") for g in grants):
            return None
        return grants

    async def _parent_grants(self, parent_id: str) -> list[dict] | None:
        if parent_id not in self._parent_grant_cache:
            try:
                folder = await self.drive_data_source.files_get(
                    fileId=parent_id, supportsAllDrives=True,
                    fields="id, permissions(id, type, role, emailAddress, deleted, view)",
                )
                grants = folder.get("permissions") if "permissions" in folder else None
            except HttpError as e:
                if not sharing_refused(e):
                    # Not an answer: the item fails, so its checkpoint holds and it is read again.
                    raise
                self.logger.debug(f"Sharing of folder {parent_id} not readable: {e}")
                grants = None
            self._parent_grant_cache[parent_id] = grants
        return self._parent_grant_cache[parent_id]

    async def _content_changed(self, existing: Record, metadata: dict, source: GoogleDriveDataSource) -> bool:
        """Whether a file whose Drive revision moved has new content. A native file's `version` also moves
        on a rename or a sharing change, so its revisions decide."""
        if classify_drive_mime(metadata.get("mimeType")) is not DriveNativeKind.EXPORTABLE:
            return True
        return await native_content_changed(
            str(metadata.get("id")), existing.source_updated_at, source.revisions_list, self.logger
        )

    def _parse_datetime(self, dt_obj) -> Optional[int]:
        """Parse datetime object or string to epoch timestamp in milliseconds."""
        return parse_drive_datetime(dt_obj)

    def _pass_date_filters(self, metadata: dict) -> bool:
        """Checks if the Google Drive file passes the configured date filters."""
        return passes_date_filters(metadata, self.sync_filters)

    def _pass_extension_filter(self, metadata: dict) -> bool:
        """Checks if the Google Drive file passes the configured extension filter."""
        return passes_extension_filter(metadata, self.sync_filters)

    async def _process_drive_items_generator(
        self,
        files: List[dict],
        user_id: str,
        user_email: str,
        drive_id: str,
        *,
        bypass_folder_filter: bool = False,
        permission_type: PermissionType = PermissionType.OWNER,
    ) -> AsyncGenerator[Tuple[Optional[FileRecord], List[Permission], RecordUpdate], None]:
        """
        Process Google Drive files and yield records with their permissions.
        Generator for non-blocking processing of large datasets.

        Args:
            files: List of Google Drive file metadata
            user_id: The user's account ID
            user_email: The user's email
            drive_id: The drive ID
            bypass_folder_filter: Forwarded to `_process_drive_item`; set only by
                the placeholder sweep.
            permission_type: Forwarded to `_process_drive_item`; the access level
                to record for user_email on these items.
        """
        import asyncio

        files = await self._materialize_shortcuts(files)
        for file_metadata in files:
            try:
                if self._in_other_member_drive(file_metadata, drive_id):
                    continue
                record_update = await self._process_drive_item(
                    file_metadata,
                    user_id,
                    user_email,
                    drive_id,
                    bypass_folder_filter=bypass_folder_filter,
                    permission_type=permission_type,
                )
                if record_update and record_update.record:
                    self._sync_ledger.see(record_update.record.external_record_id)
                    files_disabled = not self.indexing_filters.is_enabled(IndexingFilterKey.FILES, default=True)
                    shared_disabled = record_update.record.is_shared and not self.indexing_filters.is_enabled(IndexingFilterKey.SHARED, default=True)
                    if files_disabled or shared_disabled or is_not_exportable(record_update.record.mime_type):
                        record_update.record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

                    yield (record_update.record, record_update.new_permissions or [], record_update)
                await asyncio.sleep(0)
            except Exception as e:
                log_skipped_part(self.logger, e, f"Error processing item in generator: {e}")
                continue

    async def _handle_record_updates(self, record_update: RecordUpdate) -> None:
        """Handle different types of record updates (new, updated, deleted)."""
        try:
            if record_update.is_deleted:
                existing_record = await self.data_entities_processor.get_record_by_external_id(
                    self.connector_id, record_update.external_record_id
                )
                if existing_record is None:
                    self.logger.debug(
                        f"Received delete for untracked external id {record_update.external_record_id}; nothing to delete"
                    )
                    return
                self.logger.debug("Deleting record: %s", existing_record.record_name)
                if existing_record.mime_type in FOLDER_MIME_TYPES:
                    # Drive may report only the folder; what is stored under it goes too, unless
                    # this account can still open it through its own share.
                    await remove_folder_confirming_contents(
                        self.data_entities_processor, self.connector_id, existing_record,
                        self._record_still_open, self.logger,
                    )
                else:
                    await self.data_entities_processor.on_record_deleted(record_id=existing_record.id)
            elif record_update.is_new:
                self.logger.debug(f"New record detected: {record_update.record.record_name}")
            elif record_update.is_updated:
                if record_update.metadata_changed:
                    self.logger.debug(f"Metadata changed for record: {record_update.record.record_name}")
                    await self.data_entities_processor.on_record_metadata_update(
                        record_update.record, content_follows=record_update.content_changed
                    )

                if record_update.permissions_changed:
                    self.logger.debug(f"Permissions changed for record: {record_update.record.record_name}")
                    await self.data_entities_processor.on_updated_record_permissions(
                        record_update.record,
                        record_update.new_permissions
                    )

                if record_update.content_changed:
                    self.logger.debug(f"Content changed for record: {record_update.record.record_name}")
                    await self.data_entities_processor.on_record_content_update(record_update.record)

        except Exception as e:
            self.logger.debug(f"Error handling record updates: {e}", exc_info=True)
            raise

    async def _apply_folder_scope_to_change(
        self, file_metadata: dict, changes_ids: set
    ) -> List[dict]:
        """
        Resolve one changed item against the folder scope, returning the metadata to sync.

        Empty when the item is out of scope (any record it left behind is deleted),
        the item alone when it is in scope, or the item plus its descendants when a
        folder just moved into scope — changes_list reports the folder itself but
        nothing inside it.
        """
        file_id = file_metadata.get("id")
        file_name = file_metadata.get("name")

        inside = await self._unlisted_scope.contains(
            file_metadata, self._tracked_folder_ids, self._fresh_drive_data_source, self.logger)
        if inside is None:
            self._owe(file_metadata, GoogleDriveError("a folder above it could not be read"))
            return []
        if not inside:
            await self._unlisted_scope.forget(
                file_id, self._tracked_folder_ids, self.data_entities_processor, self.connector_id)
            await self._delete_on_scope_exit(file_id, file_name)
            return []

        items = [file_metadata]

        is_folder = file_metadata.get("mimeType") == MimeTypes.GOOGLE_DRIVE_FOLDER.value
        if (
            self._tracked_folder_ids
            and is_folder
            and file_id not in self._folder_seed_ids
            and await has_entered_scope(
                self.data_entities_processor,
                self.connector_id,
                file_id,
                self._tracked_folder_ids,
            )
        ):
            self.logger.debug(
                f"📁 Folder {file_name} entered folder-filter scope; fetching descendants"
            )
            items.extend(await self._list_below(file_metadata, changes_ids))
        elif (
            is_folder
            and ((drive_id := file_metadata.get("driveId")) is None or drive_id in self._member_drive_ids)
            and not_live_in(drive_id, await self.data_entities_processor.get_record_by_external_id(self.connector_id, file_id))
        ):
            # Listed by the next run, which reads only what no change has named by then.
            self._unread_children.add(self._unread_entry(file_metadata))

        return items

    async def _list_below(self, folder: dict, seen_ids: set) -> list[dict]:
        """What is below a folder that a feed names, or that is owed a listing. The one place that lists for a feed.

        One folder must not keep the later changes of the feed from being read. So when a listing fails, whatever the
        reason, what was listed is returned and the folder waits with the items to read again, for as long as it fails.
        The run counts as incomplete: what it did not see is not gone, nor outside the selection."""
        items: list[dict] = []
        try:
            async for batch in fetch_folder_children(
                folder["id"], set(seen_ids), self._fresh_drive_data_source, fields=DRIVE_PERSONAL_SYNC_FILES_LIST_FIELDS,
            ):
                items.extend(listed_in_folder(batch))
        except LISTING_ERRORS as e:
            self._owe(folder, e)
        self._unlisted_scope.add_listed(folder["id"], items, self._tracked_folder_ids)
        return items

    @staticmethod
    def _unread_entry(item: dict) -> str:
        return f"{item['id']}:{item.get('driveId') or ''}"

    def _owe(self, item: dict, error: Exception) -> None:
        """Keep an item, a folder or a shortcut for a later run of the feed, which reads it and what is behind it again.
        Outside a feed no run would, so the error is raised."""
        if not self._reading_feed or not isinstance(error, LISTING_ERRORS):
            raise error
        self._unread_children.add(self._unread_entry(item))
        self._sync_ledger.fail_item()
        self.logger.warning(f"An item, or what is behind it, could not be read ({error_text(error)}); it is read again next run")

    async def _read_children_again(self, sync_key: str, user_id: str, user_email: str, drive_id: str) -> None:
        """Before a feed is read: the items an earlier run of it could not read, by id."""
        key = f"{UNREAD_CHILDREN_SYNC_POINT_PREFIX}{sync_key}"
        waiting = await read_id_queue(self.drive_delta_sync_point, key)
        if not waiting:
            return
        files: list[dict] = []
        self._reading_feed = True
        self._unread_children, self._refused_children = set(), set()
        refused = FolderFailureRuns((await self.drive_delta_sync_point.read_sync_point(sync_key) or {}).get(REFUSED_READS))
        asked: list[str] = []

        async def count_refusals() -> None:
            for entry in asked:
                if entry not in self._refused_children:  # read, or failed otherwise: the refusals are not in a row
                    refused.clear(entry)
                elif refused.record_failure(entry) >= MAX_UNRECOGNISED_403_RUNS:
                    refused.clear(entry)
                    self._unread_children.discard(entry)
                    self.logger.warning(
                        f"Drive refused an item {MAX_UNRECOGNISED_403_RUNS} times in a row; given up: its next change or a "
                        "full sync brings it"
                    )
            if refused.changed:
                await self.drive_delta_sync_point.update_sync_point(sync_key, {REFUSED_READS: refused.to_stored()})

        # Counted after the items are stored, which may be refused too (their sharing); also when that stops early.
        try:
            for entry in waiting[:MAX_CHILDREN_READ_AGAIN]:
                file_id, _, item_drive_id = entry.partition(":")
                try:
                    await self._get_fresh_datasource()
                    item = await read_returned(
                        self.drive_data_source, {"id": file_id, "driveId": item_drive_id or None, LISTED_IN_FOLDER: True},
                        DRIVE_PERSONAL_SYNC_FILE_RESOURCE_FIELDS,
                    )
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Item {file_id} could not be read by id: {e}")
                    self._sync_ledger.fail_item(file_id)
                    self._note_unread_child(entry, e)
                else:
                    if item:
                        found = [item]
                        if not self._unlisted_scope.proves(item, self._tracked_folder_ids):
                            found = await self._apply_folder_scope_to_change(item, set())      # it may have left
                        files.extend(found)
                        if found == [item] and item.get("mimeType") == MimeTypes.GOOGLE_DRIVE_FOLDER.value:      # it may be owed a listing
                            for below in await self._list_below(item, set()):
                                stored = await self.data_entities_processor.get_record_by_external_id(
                                    self.connector_id, below["id"])
                                if (place_unconfirmed(stored, below) or not_live_in(below.get("driveId"), stored)) and pass_folder_filter(below, self._tracked_folder_ids):
                                    files.append(below)
                asked.append(entry)
            await self._consume_files(files, user_id, user_email, drive_id)
        except asyncio.CancelledError:      # the list itself is as it was: those read and not stored are read again
            await finish_when_stopped(count_refusals(), "The count of refused items", self.logger)
            raise
        except Exception:
            try:
                await count_refusals()
            except Exception as e:  # the failure that stopped the writes is the one to report
                self.logger.warning(f"The count of refused items could not be saved: {error_text(e)}")
            raise
        await count_refusals()
        # Those still unread wait behind the ones no run has asked for yet.
        await self._write_unread_children(
            key, [*waiting[MAX_CHILDREN_READ_AGAIN:], *sorted(self._unread_children)], read=waiting)

    async def _keep_unread_children(self, sync_key: str) -> None:
        """After each page, so a feed that is held or stops later loses none."""
        if not self._unread_children:
            return
        key = f"{UNREAD_CHILDREN_SYNC_POINT_PREFIX}{sync_key}"
        waiting = await read_id_queue(self.drive_delta_sync_point, key)
        await self._write_unread_children(
            key, list(dict.fromkeys([*waiting, *sorted(self._unread_children)])), read=waiting)

    def _note_unread_child(self, entry: str, error: Exception) -> None:
        self._unread_children.add(entry)
        if isinstance(error, HttpError) and (is_permission_denied_403(error) or is_unrecognised_403(error)):
            self._refused_children.add(entry)

    async def _write_unread_children(self, key: str, waiting: list[str], *, read: list[str]) -> None:
        if waiting:
            self.logger.warning(
                f"{len(waiting)} item(s) wait to be read again by id, {MAX_CHILDREN_READ_AGAIN} a run, in turn"
            )
        await write_id_queue(self.drive_delta_sync_point, key, waiting, MAX_CHILDREN_READ_AGAIN, read=read)
        self._unread_children, self._refused_children = set(), set()

    async def _delete_on_scope_exit(
        self, file_id: str, file_name: Optional[str]
    ) -> None:
        """
        Delete the record left behind by an item that moved out of the tracked folder
        scope. A folder takes its whole subtree with it.
        """
        exited_scope, existing_record = await has_exited_scope(
            self.data_entities_processor,
            self.connector_id,
            file_id,
            self._tracked_folder_ids,
        )
        if not exited_scope:
            self.logger.debug(
                f"Item {file_name} outside folder filter and has no tracked record; nothing to do"
            )
            return

        if existing_record.mime_type in FOLDER_MIME_TYPES:
            self.logger.debug(
                "📁 Folder %s exited folder-filter scope; deleting folder and descendants",
                existing_record.record_name,
            )
            result = await self.data_entities_processor.on_records_deleted_cascade(
                [existing_record.id], self.connector_id
            )
            total_deleted = len((result or {}).get("deleted_records") or [])
            self.logger.debug(
                "Deleted folder %s and %d descendant(s)",
                existing_record.record_name,
                max(total_deleted - 1, 0),
            )
        else:
            self.logger.debug(
                "File %s exited folder-filter scope; deleting record",
                existing_record.record_name,
            )
            await self.data_entities_processor.on_record_deleted(
                record_id=existing_record.id
            )

    async def _expand_folder_scope(self) -> None:
        """
        Resolve the configured seed folders into the full set of folder IDs to sync
        (seeds plus every descendant subfolder this account can enumerate).

        A seed the account cannot see, or cannot list the children of, contributes
        nothing to the scope, so it is reported rather than silently narrowing the
        sync to nothing.
        """
        if not self._folder_seed_ids:
            return

        stored = await self.drive_delta_sync_point.read_sync_point(PERSONAL_DRIVE_SYNC_POINT_KEY)
        failing = FolderFailureRuns((stored or {}).get(HELD_FILTER_FOLDERS))
        failing.keep_only(self._folder_seed_ids)

        frontier: List[str] = []
        drive_id_by_folder: Dict[str, Optional[str]] = {}
        retry_error: HttpError | None = None
        try:
            for folder_id in sorted(self._folder_seed_ids):
                try:
                    probe = await probe_can_list_children(
                        folder_id, self._fresh_drive_data_source, self.logger
                    )
                except HttpError as e:
                    if not is_unrecognised_403(e):
                        raise
                    runs = failing.record_failure(folder_id)
                    if runs < MAX_UNRECOGNISED_403_RUNS:
                        self.logger.warning(
                            f"📁 Could not check selected folder {folder_id}: Google Drive refused "
                            "it with no reason this connector recognises (HTTP 403). This run stops "
                            "so the folder is not dropped by mistake, and it is tried again next run "
                            f"(attempt {runs} of {MAX_UNRECOGNISED_403_RUNS})."
                        )
                        retry_error = retry_error or e
                        continue
                    log_skipped_part(
                        self.logger, e, f"📁 Leaving selected folder {folder_id} out of this sync: Google Drive has "
                        "refused it with no reason this connector recognises (HTTP 403) on "
                        f"{MAX_UNRECOGNISED_403_RUNS} runs in a row, so the rest of the drive syncs "
                        "without it. Check that this account can still open the folder in Google "
                        "Drive, or remove it from the folder filter. It is tried again on every "
                        "run: once it can be read, new changes inside it sync again, and a full "
                        "sync brings in what it already holds."
                    )
                    self._unseen_folder_ids.add(folder_id)
                    continue
                failing.clear(folder_id)
                if probe is None:
                    self._unseen_folder_ids.add(folder_id)
                    self.logger.warning(
                        f"📁 Seed folder {folder_id} is not visible to this account; "
                        "its subtree will not be synced"
                    )
                    continue
                listed_id = adopt_shortcut_seed_target(
                    folder_id, probe, self._folder_seed_ids, self._tracked_folder_ids
                )
                if not probe.can_list_children:
                    self._blocked_folder_ids.add(listed_id)
                    self.logger.warning(
                        f"📁 Seed folder {listed_id} cannot be listed by this account; "
                        "its subtree will not be synced"
                    )
                    continue
                frontier.append(listed_id)
                drive_id_by_folder[listed_id] = probe.drive_id
        finally:
            # Every refused seed is counted before the run fails, so seeds refused together
            # use their runs together.
            await self._save_filter_folder_failures(failing)

        if retry_error is not None:
            raise retry_error

        if not frontier:
            return

        # The first sync lists everything once, so it waits until every selected folder can be listed.
        failed: dict[str, Exception] | None = {} if (stored or {}).get("pageToken") else None
        expansion = await build_tracked_folder_ids(
            frontier,
            self._fresh_drive_data_source,
            self.logger,
            drive_id_by_folder=drive_id_by_folder,
            failed=failed,
        )

        self._tracked_folder_ids |= expansion.tracked
        self._blocked_folder_ids |= expansion.blocked
        if failed:
            await self._unlisted_scope.keep_stored(
                failed, self._tracked_folder_ids, self.data_entities_processor, self.connector_id)

        self.logger.info(
            f"📁 Folder filter active: {len(self._tracked_folder_ids)} tracked folder(s)"
        )
        if self._blocked_folder_ids:
            self.logger.warning(
                f"📁 {len(self._blocked_folder_ids)} folder(s) cannot be listed by this "
                f"account, so their subtrees are not in scope: "
                f"{sorted(self._blocked_folder_ids)}"
            )

    async def _save_filter_folder_failures(self, failing: FolderFailureRuns) -> None:
        if failing.changed:
            await self.drive_delta_sync_point.update_sync_point(
                PERSONAL_DRIVE_SYNC_POINT_KEY, {HELD_FILTER_FOLDERS: failing.to_stored()}
            )

    async def _sweep_placeholder_records(
        self, user_id: str, user_email: str, drive_id: str
    ) -> None:
        """Backfill the ancestor breadcrumb for placeholder stubs left unreconciled.

        The folder_ids filter doesn't respect hierarchy: a selected folder is synced
        while its Drive ancestors are filtered out, leaving stubs keyed by the
        ancestors' file ids with no real name, url or permissions.

        Runs once per drive (My Drive and each member shared drive), over the stubs
        filed under that drive, so each ancestor is written into its own record group.

        This is an ancestor-closure walk over child->parent pointers, implemented as a
        frontier BFS with a ``visited`` set (dedup + cycle guard) and a boundary that
        stops at ancestors already materialized as real records or at the drive root:

          - seed the frontier from the stubs this sync left behind (one DB query);
          - fetch each frontier level from source (bounded concurrency) and sync it as
            a normal folder record — only folders can be parents in Drive, and folders
            carry no content, so nothing out-of-scope becomes indexable;
          - expand to each fetched record's parent, skipping ones already visited or
            already real in the graph, until the frontier drains.

        Reconciliation is keyed by external id and idempotent, so an interrupted sweep
        is completed by the next sync's sweep.

        On a full sync under the folder filter, ancestors an earlier sweep already made
        real are walked too: the listing skips them, so unless they are rewritten here
        the stale-record cleanup deletes them and the selected folders lose their path.
        """
        await self._relink_seeds_with_new_parents(user_id, user_email, drive_id)
        rewrite_real_ancestors = bool(self._folder_seed_ids) and not self._sync_ledger.incremental

        def needs_backfill(record: Record) -> bool:
            if record.is_placeholder:
                return True
            return rewrite_real_ancestors and record.external_record_id not in self._sync_ledger.seen

        visited: set = set()
        seeds = [
            stub
            for stub in await self.data_entities_processor.get_placeholder_records(self.connector_id)
            if stub.external_record_group_id == drive_id
        ]
        if rewrite_real_ancestors:
            seeds = [*seeds, *await self._out_of_scope_seed_parents(drive_id)]
        frontier: List[Record] = []
        for stub in seeds:
            if stub.external_record_id not in visited:
                visited.add(stub.external_record_id)
                frontier.append(stub)

        total = 0
        while frontier:
            self.logger.debug(f"📁 Placeholder sweep: backfilling {len(frontier)} ancestor(s)")
            metadata_by_id = await fetch_ancestor_metadata(
                frontier,
                self._fresh_drive_data_source,
                self.logger,
                fields=DRIVE_PERSONAL_SYNC_FILE_RESOURCE_FIELDS,
                concurrency=ANCESTOR_FETCH_CONCURRENCY,
            )

            backfills: List[Tuple[Record, List[Permission]]] = []
            async for record, permissions, _update in self._process_drive_items_generator(
                list(metadata_by_id.values()),
                user_id,
                user_email,
                drive_id,
                bypass_folder_filter=True,
            ):
                record.is_placeholder = False
                backfills.append((record, permissions))

            if backfills:
                # Creates/updates the ancestors and, via _handle_parent_record, materializes
                # the next level's parent stubs so we can pick them up below.
                await self.data_entities_processor.on_new_records(backfills)

            next_frontier = await settle_ancestor_level(
                self.data_entities_processor, self.connector_id, frontier,
                [record for record, _ in backfills], visited, needs_backfill, self._sync_ledger.keep_ancestor,
            )

            total += len(frontier)
            if total > PLACEHOLDER_SWEEP_SAFETY_MAX:
                self.logger.error(
                    f"Placeholder sweep exceeded safety bound ({PLACEHOLDER_SWEEP_SAFETY_MAX}); aborting"
                )
                # Touched but not read: kept as stored. The ancestors above them were not even reached, so the run
                # is incomplete: neither a full sync's unlink nor its cleanup may take what it did not see for gone.
                self.data_entities_processor.note_kept_records(
                    self.connector_id, [record.id for record in next_frontier if record.id]
                )
                for record in next_frontier:
                    self._sync_ledger.keep_ancestor(record.external_record_id)
                self._sync_ledger.note_incomplete()
                break
            frontier = next_frontier

    async def _relink_seeds_with_new_parents(
        self, user_id: str, user_email: str, drive_id: str
    ) -> None:
        """Run selected folders whose parent became visible through the normal change path.

        The parent is then recorded as a stub, which the sweep that follows fills in.
        """
        if not self._folder_seed_ids:
            return
        for metadata in await seeds_with_new_parent(
            self._folder_seed_ids,
            self.data_entities_processor,
            self.connector_id,
            self._fresh_drive_data_source,
            DRIVE_PERSONAL_SYNC_FILE_RESOURCE_FIELDS,
            self.logger,
        ):
            async for _record, _permissions, update in self._process_drive_items_generator(
                [metadata], user_id, user_email, drive_id
            ):
                await self._handle_record_updates(update)

    async def _out_of_scope_seed_parents(self, drive_id: str) -> List[Record]:
        """Real records directly above a selected folder in this drive that this run did not list."""
        parents: List[Record] = []
        for seed_id in sorted(self._folder_seed_ids):
            seed = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, seed_id
            )
            if seed is None or seed.external_record_group_id != drive_id:
                continue
            parent_ext_id = seed.parent_external_record_id
            if not parent_ext_id or parent_ext_id in self._sync_ledger.seen:
                continue
            parent = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, parent_ext_id
            )
            if parent is not None and not parent.is_placeholder:
                parents.append(parent)
        return parents

    async def _sync_user_personal_drive(self, drive_id: str) -> None:
        """
        Sync user's personal Google Drive.

        If sync point doesn't exist, performs full sync using files_list.
        If sync point exists, performs incremental sync using changes_list.
        """
        # Each early return leaves My Drive unlisted, so cleanup must not treat the
        # member-drive listings that follow as the whole corpus.
        if not self.drive_data_source:
            self.logger.error("Drive data source not initialized")
            self._sync_ledger.note_incomplete()
            return

        # Get user info
        fields = 'user(displayName,emailAddress,permissionId)'
        await self._get_fresh_datasource()
        user_about = await self.drive_data_source.about_get(fields=fields)
        user_id = user_about.get('user', {}).get('permissionId')
        user_email = user_about.get('user', {}).get('emailAddress')

        if not user_id or not user_email:
            self.logger.warning("Failed to get user information")
            self._sync_ledger.note_incomplete()
            return

        sync_point_key = PERSONAL_DRIVE_SYNC_POINT_KEY
        org_id = self.data_entities_processor.org_id

        # Resolve the folder scope on every sync (full and incremental) so new and
        # deleted subfolders at the source are reflected before items are filtered below.
        await self._expand_folder_scope()

        # Check if sync point exists
        sync_point_data = await self.drive_delta_sync_point.read_sync_point(sync_point_key)
        page_token = sync_point_data.get("pageToken") if sync_point_data else None

        if not page_token:
            # Full sync: no sync point exists
            self.logger.info("🆕 Starting full sync for Google Drive (no sync point found)")
            await self._perform_full_sync(sync_point_key, org_id, user_id, user_email, drive_id)
        else:
            # Incremental sync: sync point exists
            self.logger.info("🔄 Starting incremental sync for Google Drive")
            await self._read_children_again(sync_point_key, user_id, user_email, drive_id)
            try:
                await self._perform_incremental_sync(sync_point_key, org_id, user_id, user_email, page_token, drive_id)
            except asyncio.CancelledError:
                await save_when_stopped(
                    self.drive_delta_sync_point, f"{UNREAD_CHILDREN_SYNC_POINT_PREFIX}{sync_point_key}", self._unread_children, self.logger)
                raise
            except Exception:
                await self._keep_unread_children(sync_point_key)
                raise

        # Backfill placeholder ancestors that out-of-scope sync filters left unreconciled.
        await self._sweep_placeholder_records(user_id, user_email, drive_id)

    async def _perform_full_sync(self, sync_point_key: str, org_id: str, user_id: str, user_email: str, drive_id: str) -> None:
        """
        Perform full sync by fetching all files using files_list.

        Args:
            sync_point_key: Key for storing sync point
            org_id: Organization ID
            user_id: User's account ID
            user_email: User's email
            drive_id: Drive ID
        """
        # Get start page token for future incremental syncs
        await self._get_fresh_datasource()
        start_token_response = await self.drive_data_source.changes_get_start_page_token()
        start_page_token = start_token_response.get("startPageToken")

        if not start_page_token:
            self.logger.warning("Failed to get start page token")
            self._sync_ledger.note_incomplete()
            return

        self.logger.debug(f"📋 Start page token: {start_page_token[:20]}...")
        self._sync_ledger.note_full_listing()
        failures_before = self._sync_ledger.item_failures
        stored_point = await self.drive_delta_sync_point.read_sync_point(sync_point_key)

        total_files = 0
        batch_records = []
        batch_size = self.batch_size
        walk = DrivePageWalk()
        list_params = {
            "q": "trashed=false",
            "pageSize": _DRIVE_LIST_PAGE_SIZE,
            "fields": DRIVE_PERSONAL_SYNC_FILES_LIST_FIELDS,
        }

        async def _list_files(**params: object) -> dict:
            await self._get_fresh_datasource()
            return await self.drive_data_source.files_list(**params)

        async for files in iter_drive_pages(
            _list_files, list_params, "files", self.logger, walk
        ):
            if not files:
                continue
            async for record, perms, update in self._process_drive_items_generator(
                files,
                user_id,
                user_email,
                drive_id
            ):
                if update.is_deleted:
                    await self._handle_record_updates(update)
                    continue
                elif update.is_updated:
                    await self._handle_record_updates(update)
                    continue
                else:
                    batch_records.append((record, perms))
                    total_files += 1

                    if len(batch_records) >= batch_size:
                        self.logger.debug(f"💾 Processing batch of {len(batch_records)} records")
                        await self.data_entities_processor.on_new_records(batch_records)
                        batch_records = []
                        await asyncio.sleep(0)

        if batch_records:
            self.logger.debug(f"💾 Processing final batch of {len(batch_records)} records")
            await self.data_entities_processor.on_new_records(batch_records)

        if walk.stopped_on_repeat:
            self._sync_ledger.note_incomplete()
            raise GoogleDriveError(
                "Google Drive repeated a page token during full sync; checkpoint not saved"
            )

        # Seed shared drive items shared individually with this user. Runs before the
        # page token is stored so a failure here replays on the next run instead of
        # being skipped for good; afterwards changes_list carries the deltas.
        holds = SharedFolderWalkHolds(
            await self.drive_delta_sync_point.read_sync_point(sync_point_key)
        )
        try:
            total_files += await self._sync_shared_with_me(
                user_id, user_email, drive_id, holds=holds, walk=walk
            )
        except Exception:
            if holds.changes():
                await self.drive_delta_sync_point.update_sync_point(sync_point_key, holds.changes())
            raise

        hold = hold_again(stored_point) if self._sync_ledger.item_failures > failures_before else None
        if walk.incomplete or hold is not None:
            # Files a partial listing left out are not changes, so the changes feed
            # would never return them; only another full listing can. A failed item too;
            # the ledger already names it.
            if walk.incomplete:
                self._sync_ledger.note_incomplete()
            if holds.changes() or hold:
                await self.drive_delta_sync_point.update_sync_point(
                    sync_point_key, {**holds.changes(), **(hold or {})}
                )
            self.logger.warning(
                "Full sync listing was incomplete; page token not saved, the next run lists again"
            )
            return

        # Save start page token to sync point for future incremental syncs
        await self.drive_delta_sync_point.update_sync_point(
            sync_point_key,
            {"pageToken": start_page_token, **holds.checkpoint_changes(), **released(stored_point)}
        )

        self.logger.info(f"✅ Full sync completed. Processed {total_files} files. Saved page token: {start_page_token[:20]}...")

    async def _sync_shared_with_me(
        self,
        user_id: str,
        user_email: str,
        drive_id: str,
        *,
        holds: SharedFolderWalkHolds | None = None,
        walk: DrivePageWalk | None = None,
    ) -> int:
        """
        Seed items that live in a shared drive and were shared individually with this user.

        The full sync above runs with Drive's defaults, which drop every shared drive item
        regardless of how access was granted. Scoping this to `sharedWithMe` rather than
        setting includeItemsFromAllDrives on that listing keeps the seed to individual
        grants: shared drive membership leaves sharedWithMeTime unset, so drives the user
        belongs to are not enumerated here.

        `holds` counts the runs a shared folder's walk has failed on an unrecognised 403,
        so one such folder is skipped after MAX_UNRECOGNISED_403_RUNS instead of failing
        every full sync; without it every such failure is raised.

        Returns:
            Number of records queued for processing.
        """
        self.logger.info("Syncing shared with me items")

        if walk is None:
            walk = DrivePageWalk()
        batch_records = []
        total_files = 0
        page_token = None
        seen_page_tokens: set[str] = set()
        # Persists across pages so a subtree already pulled in behind one shared folder
        # is not re-walked when an overlapping/nested share surfaces on a later page.
        seen_ids: set = set()

        while True:
            list_params = {
                "q": "sharedWithMe = true and trashed = false",
                "pageSize": _DRIVE_LIST_PAGE_SIZE,
                "supportsAllDrives": True,
                "includeItemsFromAllDrives": True,
                "fields": DRIVE_PERSONAL_SYNC_FILES_LIST_FIELDS,
            }

            if page_token:
                if page_token in seen_page_tokens:
                    self._sync_ledger.note_incomplete()
                    raise GoogleDriveError(
                        "Google Drive repeated a page token while listing shared-with-me files"
                    )
                seen_page_tokens.add(page_token)
                list_params["pageToken"] = page_token

            await self._get_fresh_datasource()
            files_response = await self.drive_data_source.files_list(**list_params)
            if not isinstance(files_response, dict):
                walk.incomplete = True
                break
            if files_response.get("incompleteSearch") is True:
                self.logger.warning("Google Drive reported incompleteSearch while listing shared-with-me files")
                walk.incomplete = True

            # Items without a driveId are personal-drive shares, which the full sync
            # listing already returned. Already-seen ids are dropped too, in case an
            # earlier page's folder expansion already pulled this item in.
            files = [
                file_metadata
                for file_metadata in files_response.get("files", [])
                if file_metadata.get("driveId")
                and file_metadata.get("id") not in seen_ids
                and not self._in_other_member_drive(file_metadata, drive_id)
            ]

            # A shared folder arrives without its contents: sharedWithMeTime marks only
            # the item actually shared, and Drive has no recursive parent operator.
            # drive_scoped=False keeps the walk on the user corpus, since corpora=drive
            # needs shared drive membership and this path does not have it.
            seen_ids.update(file_id for f in files if (file_id := f.get("id")))
            for folder in [f for f in files if f.get("mimeType") == MimeTypes.GOOGLE_DRIVE_FOLDER.value]:
                found = []
                try:
                    async for child_batch in fetch_folder_children(
                        folder["id"],
                        seen_ids,
                        self._fresh_drive_data_source,
                        fields=DRIVE_PERSONAL_SYNC_FILES_LIST_FIELDS,
                        drive_scoped=False,
                        walk=walk,
                    ):
                        found.extend(child_batch)
                except HttpError as e:
                    if (
                        e.resp.status in (HttpStatusCode.FORBIDDEN.value, HttpStatusCode.NOT_FOUND.value)
                        and not is_retryable_403(e)
                    ):
                        # Folder genuinely gone or access revoked since it was listed above;
                        # there is nothing to replay, so this is safe to skip permanently.
                        self.logger.warning(
                            f"Shared folder {folder['id']} no longer accessible (HTTP {e.resp.status}); skipping"
                        )
                        continue
                    if holds is not None and is_unrecognised_403(e):
                        if holds.give_up(folder["id"], e):
                            self.logger.error(
                                f"Skipping the contents of shared folder {folder['id']}: Google Drive "
                                "has refused to list them with no reason this connector recognises (HTTP 403) on "
                                f"{MAX_UNRECOGNISED_403_RUNS} runs in a row. The folder itself is synced "
                                "and the rest of the sync goes on. Check that the folder is still shared "
                                "with this account, then run a full sync of this connector to bring its "
                                "files in."
                            )
                            continue
                        self.logger.warning(
                            f"Could not list shared folder {folder['id']}: Google Drive refused with no "
                            "reason this connector recognises (HTTP 403). The rest of the walk goes on, "
                            "but this run stops before saving its checkpoint, so the folder is read "
                            f"again next run (attempt {holds.runs.runs(folder['id'])} of "
                            f"{MAX_UNRECOGNISED_403_RUNS})."
                        )
                        continue
                    # Anything else (rate limiting -- including a 403 with a
                    # rateLimitExceeded/userRateLimitExceeded reason -- transient 5xx,
                    # etc.) must not be swallowed: the sync-point save below would then
                    # permanently skip this folder's descendants since incremental sync
                    # never replays them.
                    self.logger.warning(
                        f"Failed to list children of shared folder {folder['id']}: {e}"
                    )
                    raise
                except Exception as e:
                    self.logger.warning(
                        f"Failed to list children of shared folder {folder['id']}: {e}"
                    )
                    raise

                if holds is not None:
                    holds.walked(folder["id"])
                seen_ids.update(c["id"] for c in found if c.get("id"))
                files.extend(found)

            if files:
                async for record, perms, update in self._process_drive_items_generator(
                    files,
                    user_id,
                    user_email,
                    drive_id,
                    permission_type=PermissionType.READ,
                ):
                    if update.is_deleted or update.is_updated:
                        await self._handle_record_updates(update)
                        continue

                    batch_records.append((record, perms))
                    total_files += 1

                    if len(batch_records) >= self.batch_size:
                        self.logger.debug(f"💾 Processing batch of {len(batch_records)} shared with me records")
                        await self.data_entities_processor.on_new_records(batch_records)
                        batch_records = []
                        await asyncio.sleep(0)

            # Paging is driven by the token alone: an empty page here only means everything
            # on it was filtered out, not that the listing is exhausted.
            page_token = files_response.get("nextPageToken")
            if not page_token:
                break

        if batch_records:
            self.logger.debug(f"💾 Processing final batch of {len(batch_records)} shared with me records")
            await self.data_entities_processor.on_new_records(batch_records)

        if holds is not None:
            holds.raise_if_retrying()
        if walk.incomplete:
            self._sync_ledger.note_incomplete()

        self.logger.info(f"✅ Synced {total_files} shared with me item(s)")
        return total_files

    async def _perform_incremental_sync(self, sync_point_key: str, org_id: str, user_id: str, user_email: str, page_token: str, drive_id: str) -> None:
        """
        Perform incremental sync by fetching changes using changes_list.

        Args:
            sync_point_key: Key for storing sync point
            org_id: Organization ID
            user_id: User's account ID
            user_email: User's email
            page_token: Page token from sync point
            drive_id: Drive ID
        """
        self._sync_ledger.note_incremental()
        self._reading_feed = True
        failures_before = self._sync_ledger.item_failures
        current_page_token = page_token
        total_changes = 0
        batch_records = []
        batch_size = self.batch_size

        while True:
            # Prepare changes_list parameters
            changes_params = {
                "pageToken": current_page_token,
                "pageSize": _DRIVE_LIST_PAGE_SIZE,
                "includeRemoved": True,
                "restrictToMyDrive": False,
                "supportsAllDrives": True,
                "includeItemsFromAllDrives": True,
                # Specify fields to retrieve
                "fields": DRIVE_PERSONAL_SYNC_CHANGES_LIST_FIELDS,
            }

            # Fetch changes
            self.logger.debug(f"📥 Fetching changes page (token: {current_page_token[:20]}...)")
            await self._get_fresh_datasource()
            changes_response = await self.drive_data_source.changes_list(**changes_params)

            self.logger.debug(f"changes_response keys: {changes_response.keys()}")

            changes = changes_response.get("changes", [])

            # All non-removed file ids in this changes page. Used to dedupe
            # against recursively-fetched folder children below: a newly
            # created subtree reports every node in changes_list, so each
            # descendant must be skipped during recursion to avoid processing
            # it twice.
            changes_ids = {
                change["file"]["id"]
                for change in changes
                if not change.get("removed") and change.get("file") and change["file"].get("id")
            }

            # Extract files from changes
            files = []
            for change in changes:
                if change.get("changeType", "file") != "file":
                    continue
                is_removed = change.get("removed", False)
                file_metadata = change.get("file")
                item_drive_id = (file_metadata or {}).get("driveId") or change.get("driveId")
                if item_drive_id and item_drive_id in self._member_drive_ids:
                    continue
                file_name = (file_metadata or {}).get("name")
                is_trashed = bool(file_metadata and file_metadata.get("trashed"))

                if is_removed or is_trashed:
                    # Trashing is treated the same as a permanent delete: Drive
                    # reports moves to Trash as a normal (removed=False) change
                    # carrying trashed=true on the file, not as a `removed` change.
                    file_id = change.get("fileId") or (file_metadata or {}).get("id")
                    if file_id:
                        if is_trashed and not is_removed:
                            self.logger.debug("🗑️ Item (%s) is trashed", file_name if file_name else file_id)
                        if is_removed:
                            self.logger.debug("🗑️ Item (%s) is deleted", file_id)
                        deleted_update = RecordUpdate(
                            record=None,
                            is_new=False,
                            is_updated=False,
                            is_deleted=True,
                            metadata_changed=False,
                            content_changed=False,
                            permissions_changed=False,
                            external_record_id=file_id
                        )
                        await self._handle_record_updates(deleted_update)
                    continue

                if file_metadata:
                    if not file_metadata.get("id"):
                        self.logger.warning(
                            "Skipping Drive change whose file metadata has no id"
                        )
                        continue

                    files.extend(
                        await self._apply_folder_scope_to_change(
                            file_metadata, changes_ids
                        )
                    )

            # Process files using generator (only if there are files)
            if files:
                async for record, perms, update in self._process_drive_items_generator(
                    files,
                    user_id,
                    user_email,
                    drive_id
                ):
                    if update.is_deleted:
                        await self._handle_record_updates(update)
                        continue
                    elif update.is_updated:
                        self.logger.debug(f"📝 Record updated: {record.record_name}")
                        await self._handle_record_updates(update)
                        continue
                    else:
                        batch_records.append((record, perms))
                        total_changes += 1

                        # Process in batches
                        if len(batch_records) >= batch_size:
                            self.logger.debug(f"💾 Processing batch of {len(batch_records)} records")
                            await self.data_entities_processor.on_new_records(batch_records)
                            batch_records = []
                            await asyncio.sleep(0)
            await self._keep_unread_children(sync_point_key)

            # Get next page token
            next_page_token = changes_response.get("nextPageToken")
            new_start_page_token = changes_response.get("newStartPageToken")

            if next_page_token:
                # More pages to fetch
                current_page_token = next_page_token
                self.logger.debug(f"📄 More pages available, continuing with token: {current_page_token[:20]}...")
            elif new_start_page_token:
                # Sync complete, save the new start token for next sync
                current_page_token = new_start_page_token
                self.logger.debug(f"✅ Sync complete, new start token: {current_page_token[:20]}...")
                break
            else:
                self.logger.warning("⚠️ No nextPageToken or newStartPageToken found")
                break

        # Process remaining records
        if batch_records:
            self.logger.debug(f"💾 Processing final batch of {len(batch_records)} records")
            await self.data_entities_processor.on_new_records(batch_records)

        stored_point = await self.drive_delta_sync_point.read_sync_point(sync_point_key)
        if self._sync_ledger.item_failures > failures_before:
            hold = hold_again(stored_point)
            if hold is not None:
                await self.drive_delta_sync_point.update_sync_point(sync_point_key, hold)
                self.logger.warning("Some changes could not be stored; they are read again next run")
                return
            self.logger.error(
                f"Some changes failed on {MAX_HELD_RUNS} runs in a row; moving on. They are synced again "
                "when the items change next, or by a full sync."
            )
        # Update sync point with latest page token
        if current_page_token and current_page_token != page_token:
            self.logger.debug(f"💾 Updating sync point from {page_token[:20]}... to {current_page_token[:20]}...")
            await self.drive_delta_sync_point.update_sync_point(
                sync_point_key,
                {"pageToken": current_page_token, **released(stored_point)}
            )
            self.logger.info(f"✅ Incremental sync completed. Processed {total_changes} changes.")
        else:
            self.logger.warning("⚠️ Sync point not updated (token unchanged or invalid)")


    async def test_connection_and_access(self) -> bool:
        """Ask Drive whose account the stored token opens.

        Enabling the connector is gated on this check, so it has to reach Google: a
        revoked or expired refresh token only shows up when a call is made, and a
        check that never made one let a connector that can no longer sync look healthy.
        """
        self.logger.info("Testing connection and access to Google Drive")
        if not self.drive_data_source:
            self.logger.error("Drive data source not initialized. Call init() first.")
            return False
        try:
            if not self.google_client or self.google_client.get_client() is None:
                self.logger.error("Google client not initialized. Call init() first.")
                return False
            await self._get_fresh_datasource()
            about = await self.drive_data_source.about_get(fields="user(emailAddress)")
        except Exception as e:
            self.logger.error("Google Drive refused the connection test: %s", e)
            message = message_for_connection_failure(e, personal=True)
            if message:
                raise ConnectorInitError(message) from e
            if is_source_outage(e):
                raise
            return False

        if not (about or {}).get("user"):
            self.logger.error(f"❌ Google Drive connection test returned no account: {about!r}")
            return False
        return True

    async def _stream_google_api_request(self, request, error_context: str = "download") -> AsyncGenerator[bytes, None]:
        """Stream a Drive media request. ``MediaIoBaseDownload`` stays in this module so tests can patch it."""
        if not self.drive_data_source:
            raise connector_not_ready(self.display_name)
        async for chunk in stream_media_request(
            self.drive_data_source.execute,
            request,
            downloader_cls=MediaIoBaseDownload,
            chunk_size=_DRIVE_DOWNLOAD_CHUNK_SIZE,
            logger=self.logger,
            connector_name=self.display_name,
            error_context=error_context,
        ):
            yield chunk

    async def _convert_to_pdf(self, file_path: str, temp_dir: str) -> str:
        """Convert a file to PDF. The source path must already be a safe name."""
        return await libreoffice_to_pdf(file_path, temp_dir)

    async def _get_file_metadata_from_drive(self, file_id: str) -> Dict:
        """Get file metadata from Google Drive API via ``files.get``."""
        try:
            drive_service = self.google_client.get_client()
            metadata_request = drive_service.files().get(
                fileId=file_id,
                fields=DRIVE_PERSONAL_SYNC_FILE_RESOURCE_FIELDS,
                supportsAllDrives=True,
            )
            return await self.drive_data_source.execute(metadata_request.execute)
        except HttpError as http_error:
            self.logger.error(f"Error fetching file metadata from Drive: {str(http_error)}")
            raise map_source_status(
                http_error.resp.status, connector=self.display_name
            ) from http_error
        except Exception as e:
            self.logger.error(f"Error getting file metadata: {str(e)}")
            raise to_stream_error(e, connector=self.display_name) from e

    def get_signed_url(self, record: Record) -> Optional[str]:
        """Get a signed URL for a specific record."""
        raise NotImplementedError("get_signed_url is not yet implemented for Google Drive")

    async def _stream_drive(self) -> tuple:
        """Datasource for downloads.

        A second Drive service keeps indexing downloads off the sync transport.
        Tests and any client without OAuth credentials keep using the sync client.
        """
        client = self.google_client.get_client()
        http = getattr(client, "_http", None)
        credentials = getattr(http, "credentials", None)
        if not isinstance(credentials, Credentials):
            return client, self.drive_data_source
        await self._get_fresh_datasource()
        credentials = self.google_client.get_client()._http.credentials
        if self._stream_data_source is None:
            from googleapiclient.discovery import build

            service = build("drive", "v3", credentials=credentials)
            install_send_safe_http(service, timeout=GOOGLE_HTTP_TIMEOUT_SECONDS)
            self._stream_service = service
            self._stream_data_source = GoogleDriveDataSource(
                service, executor=self._drive_executor, resilience=self.resilience
            )
        else:
            self._stream_service._http.credentials = credentials
        return self._stream_service, self._stream_data_source

    async def _access_token(self) -> str:
        service, _source = await self._stream_drive()
        credentials = getattr(getattr(service, "_http", None), "credentials", None)
        token = getattr(credentials, "token", None)
        if not token:
            raise connector_not_ready(self.display_name)
        return token

    async def stream_record(self, record: Record, convertTo: Optional[str] = None) -> StreamingResponse:
        """Stream a record from Google Drive."""
        try:
            file_id = record.external_record_id
            file_name = record.record_name or "download"
            if not file_id:
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail="File ID not found in record",
                )
            self.logger.debug(f"Streaming Drive file: {file_id}, convertTo: {convertTo}")
            if not self.google_client or not self.drive_data_source:
                raise connector_not_ready(self.display_name)

            file_metadata = await self._get_file_metadata_from_drive(file_id)
            mime_type = file_metadata.get("mimeType", "application/octet-stream")
            if is_shortcut_mime(mime_type):
                target_id, _target_mime = shortcut_target(file_metadata)
                if not target_id:
                    raise HTTPException(
                        status_code=HttpStatusCode.UNPROCESSABLE_ENTITY.value,
                        detail="This Google Drive shortcut has no target",
                    )
                file_id = target_id
                file_metadata = await self._get_file_metadata_from_drive(file_id)
                mime_type = file_metadata.get("mimeType", "application/octet-stream")

            if is_not_exportable(mime_type):
                raise HTTPException(
                    status_code=HttpStatusCode.UNSUPPORTED_MEDIA_TYPE.value,
                    detail="This Google Drive file type cannot be exported",
                )

            drive_service, data_source = await self._stream_drive()
            wants_pdf = convertTo == MimeTypes.PDF.value
            export_mime = export_mime_for(mime_type, pdf=wants_pdf)
            if export_mime:
                extension = export_extension_for(mime_type, pdf=wants_pdf)
                streamer = GoogleExportStreamer(
                    drive_service=drive_service,
                    execute=data_source.execute,
                    get_access_token=self._access_token,
                    downloader_cls=MediaIoBaseDownload,
                    logger=self.logger,
                    connector_name=self.display_name,
                    chunk_size=_DRIVE_DOWNLOAD_CHUNK_SIZE,
                )
                return create_stream_record_response(
                    streamer.iter_export(file_id, export_mime),
                    filename=download_filename(file_name, extension),
                    mime_type=export_mime,
                    fallback_filename=f"record_{record.id}",
                )

            if wants_pdf:
                return await self._stream_converted_pdf(
                    drive_service, data_source, file_id, file_name, file_metadata, record
                )

            request = drive_service.files().get_media(fileId=file_id, supportsAllDrives=True)
            return create_stream_record_response(
                self._stream_with(data_source, request, "file download"),
                filename=download_filename(file_name, resolve_extension(file_metadata)),
                mime_type=mime_type,
                fallback_filename=f"record_{record.id}",
            )
        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(f"Error streaming record: {str(e)}", exc_info=True)
            raise to_stream_error(e, connector=self.display_name) from e

    async def _stream_with(self, data_source, request, error_context: str) -> AsyncGenerator[bytes, None]:
        async for chunk in stream_media_request(
            data_source.execute,
            request,
            downloader_cls=MediaIoBaseDownload,
            chunk_size=_DRIVE_DOWNLOAD_CHUNK_SIZE,
            logger=self.logger,
            connector_name=self.display_name,
            error_context=error_context,
        ):
            yield chunk

    async def _stream_converted_pdf(
        self,
        drive_service,
        data_source,
        file_id: str,
        file_name: str,
        file_metadata: dict,
        record: Record,
    ) -> StreamingResponse:
        extension = resolve_extension(file_metadata) or "bin"
        directory = owned_mkdtemp(CONVERSION_PREFIX, pin_while_alive=False)
        try:
            input_path = safe_conversion_input(directory, extension)
            try:
                with open(input_path, "wb") as handle:
                    request = drive_service.files().get_media(
                        fileId=file_id, supportsAllDrives=True
                    )
                    downloader = MediaIoBaseDownload(
                        handle, request, chunksize=_DRIVE_DOWNLOAD_CHUNK_SIZE
                    )
                    done = False
                    while not done:
                        _status, done = await data_source.execute(downloader.next_chunk)
            except HttpError as http_error:
                if (
                    http_error.resp.status == HttpStatusCode.FORBIDDEN.value
                    and "fileNotDownloadable" in drive_http_reasons(http_error)
                ):
                    raise not_downloadable(
                        "Google Workspace files (Sheets, Docs, Slides) cannot be "
                        "converted to PDF using direct download. Please use the "
                        "file's native export functionality.",
                        connector=self.display_name,
                    )
                raise
            pdf_path = await self._convert_to_pdf(input_path, directory)
        except BaseException:  # cancellation too: a client that went away
            remove_owned(directory)
            raise

        async def file_iterator() -> AsyncGenerator[bytes, None]:
            try:
                with open(pdf_path, "rb") as pdf_file:
                    while chunk := await asyncio.to_thread(pdf_file.read, 1024 * 1024):
                        yield chunk
            finally:
                remove_owned(directory)

        return create_stream_record_response(
            file_iterator(),
            filename=download_filename(file_name, "pdf"),
            mime_type="application/pdf",
            fallback_filename=f"record_{record.id}",
        )

    async def _create_personal_record_group(self, user_id: str, user_email: str, display_name: str, drive_id: str) -> RecordGroup:
        """Create a personal record group for the user."""
        # Fetch root drive info to get the actual drive ID

        record_group = RecordGroup(
            name=display_name,
            group_type=RecordGroupType.DRIVE.value,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            external_group_id=drive_id,
            inherit_permissions=True,
        )

        await self.data_entities_processor.on_new_record_groups([(record_group, [])])
        return record_group

    async def _create_app_user(self, user_about: Dict) -> None:
        try:

            user = AppUser(
                email=user_about.get('user').get('emailAddress'),
                full_name=user_about.get('user').get('displayName'),
                source_user_id=user_about.get('user').get('permissionId'),
                app_name=self.connector_name,
                connector_id=self.connector_id
            )
            await self.data_entities_processor.on_new_app_users([user])
        except Exception as e:
            self.logger.debug(f"❌ Error creating app user: {e}", exc_info=True)
            raise

    def _in_other_member_drive(self, metadata: dict, current_drive_id: str) -> bool:
        """True when the item lives in a member shared drive this call is not syncing."""
        item_drive_id = metadata.get("driveId")
        return bool(
            item_drive_id
            and item_drive_id in self._member_drive_ids
            and item_drive_id != current_drive_id
        )

    async def _materialize_shortcuts(self, files: List[dict]) -> List[dict]:
        if not any(is_shortcut_mime(item.get("mimeType")) for item in files):
            return files

        async def get_metadata(file_id: str) -> Optional[dict]:
            await self._get_fresh_datasource()
            try:
                return await self.drive_data_source.files_get(
                    fileId=file_id,
                    supportsAllDrives=True,
                    fields=DRIVE_PERSONAL_SYNC_FILE_RESOURCE_FIELDS,
                )
            except HttpError as error:
                if error.resp.status in (
                    HttpStatusCode.NOT_FOUND.value,
                    HttpStatusCode.FORBIDDEN.value,
                ) and not is_retryable_403(error):
                    return None
                raise

        async def list_children(folder_id: str, seen_ids: set) -> List[dict]:
            # corpora=drive needs membership; a target in any other shared drive is
            # listed through the user corpus, as shared-with-me folders are.
            target_drive = (self._shortcut_cache.get(folder_id) or {}).get("driveId")
            member = target_drive in self._member_drive_ids
            found: List[dict] = []
            async for batch in fetch_folder_children(
                folder_id,
                seen_ids,
                self._fresh_drive_data_source,
                fields=DRIVE_PERSONAL_SYNC_FILES_LIST_FIELDS,
                drive_scoped=not target_drive or member,
                folder_drive_id=target_drive if member else None,
            ):
                found.extend(batch)
            return found

        return await materialize_drive_shortcuts(
            files,
            get_metadata=get_metadata,
            list_children=list_children,
            seen=set(),
            cache=self._shortcut_cache,
            logger=self.logger,
            unresolved=self._owe,
        )

    async def _consume_files(
        self, files: List[dict], user_id: str, user_email: str, drive_id: str
    ) -> int:
        batch_records = []
        total = 0
        async for record, perms, update in self._process_drive_items_generator(
            files, user_id, user_email, drive_id
        ):
            if update.is_deleted or update.is_updated:
                await self._handle_record_updates(update)
                continue
            batch_records.append((record, perms))
            total += 1
            if len(batch_records) >= self.batch_size:
                await self.data_entities_processor.on_new_records(batch_records)
                batch_records = []
                await asyncio.sleep(0)
        if batch_records:
            await self.data_entities_processor.on_new_records(batch_records)
        return total

    async def _list_member_drives(self) -> tuple[List[dict], bool]:
        """Shared drives the user belongs to, and whether that listing finished."""
        drives: List[dict] = []
        walk = DrivePageWalk()

        async def fetch(**params: object) -> dict:
            await self._get_fresh_datasource()
            return await self.drive_data_source.drives_list(**params)

        async for page in iter_drive_pages(
            fetch,
            {"pageSize": 100, "fields": DRIVE_DRIVES_LIST_FIELDS},
            "drives",
            self.logger,
            walk,
        ):
            drives.extend(page)
        if walk.incomplete:
            self._sync_ledger.note_incomplete()
        if walk.stopped_on_repeat:
            raise GoogleDriveError(
                "Google Drive repeated a page token while listing shared drives"
            )
        return drives, not walk.incomplete

    async def _sync_member_shared_drives(
        self,
        drives: List[dict],
        user_id: str,
        user_email: str,
        *,
        listing_complete: bool,
    ) -> None:
        stored = await self.drive_delta_sync_point.read_sync_point(MEMBER_DRIVES_SYNC_POINT_KEY)
        raw_ids = stored.get("driveIds") if isinstance(stored, dict) else None
        known = set(raw_ids) if isinstance(raw_ids, list) else set()
        current: List[str] = []
        for drive in drives:
            drive_id = drive.get("id")
            if not drive_id:
                continue
            current.append(drive_id)
            await self._ensure_shared_drive_group(drive, user_id, user_email)
            try:
                await self._sync_one_shared_drive(drive, user_id, user_email)
            except HttpError as error:
                if _MEMBERSHIP_REQUIRED in drive_http_reasons(error):
                    self.logger.warning(
                        "Skipping shared drive %s for this run; Drive reported membership is required",
                        drive_id,
                    )
                    self._sync_ledger.note_skipped_drive()
                    continue
                raise
        missing = sorted(known - set(current))
        if not listing_complete:
            # A partial drives.list says nothing about the drives it left out.
            if missing:
                self.logger.warning(
                    "Shared drive listing was incomplete; keeping %d drive(s) missing from it",
                    len(missing),
                )
            await self.drive_delta_sync_point.update_sync_point(
                MEMBER_DRIVES_SYNC_POINT_KEY, {"driveIds": current + missing}
            )
            return
        not_removed: List[str] = []
        for drive_id in missing:
            if not await delete_shared_drive_records(
                self.data_entities_processor, self.connector_id, drive_id, self.logger
            ):
                not_removed.append(drive_id)
                continue
            await self.drive_delta_sync_point.delete_sync_point(
                self._shared_drive_sync_key(drive_id)
            )
        await self.drive_delta_sync_point.update_sync_point(
            MEMBER_DRIVES_SYNC_POINT_KEY, {"driveIds": current + not_removed}
        )

    def _shared_drive_sync_key(self, drive_id: str) -> str:
        return generate_record_sync_point_key(RecordType.DRIVE.value, "drives", drive_id)

    async def _ensure_shared_drive_group(
        self, drive: dict, user_id: str, user_email: str
    ) -> None:
        created = drive.get("createdTime")
        record_group = RecordGroup(
            name=drive.get("name") or "Shared drive",
            group_type=RecordGroupType.DRIVE.value,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            external_group_id=drive.get("id"),
            source_created_at=int(parse_timestamp(created)) if created else None,
        )
        permission = Permission(
            external_id=user_id,
            email=user_email,
            type=permission_for_shared_drive(drive.get("capabilities")),
            entity_type=EntityType.USER,
        )
        await self.data_entities_processor.on_new_record_groups([(record_group, [permission])])

    async def _sync_one_shared_drive(self, drive: dict, user_id: str, user_email: str) -> None:
        drive_id = drive["id"]
        sync_key = self._shared_drive_sync_key(drive_id)
        sync_point = await self.drive_delta_sync_point.read_sync_point(sync_key)
        page_token = sync_point.get("pageToken") if sync_point else None
        if not page_token:
            self._reading_feed = False
            if self._unlisted_scope.failed:
                self.logger.warning("A shared drive is listed once every selected folder can be listed; next run")
                self._sync_ledger.note_incomplete()
                return
            await self._full_sync_shared_drive(drive_id, sync_key, user_id, user_email)
        else:
            await self._read_children_again(sync_key, user_id, user_email, drive_id)
            try:
                await self._incremental_sync_shared_drive(
                    drive_id, sync_key, page_token, user_id, user_email
                )
            except asyncio.CancelledError:
                await save_when_stopped(
                    self.drive_delta_sync_point, f"{UNREAD_CHILDREN_SYNC_POINT_PREFIX}{sync_key}", self._unread_children, self.logger)
                raise
            except Exception:
                await self._keep_unread_children(sync_key)
                raise
        await self._sweep_placeholder_records(user_id, user_email, drive_id)

    async def _full_sync_shared_drive(
        self, drive_id: str, sync_key: str, user_id: str, user_email: str
    ) -> None:
        await self._get_fresh_datasource()
        start = await self.drive_data_source.changes_get_start_page_token(
            driveId=drive_id, supportsAllDrives=True
        )
        start_token = (start or {}).get("startPageToken")
        if not start_token:
            self.logger.warning("Failed to get a start page token for shared drive %s", drive_id)
            self._sync_ledger.note_incomplete()
            return
        self._sync_ledger.note_full_listing()
        failures_before = self._sync_ledger.item_failures
        walk = DrivePageWalk()
        if self._tracked_folder_ids:
            await self._sync_tracked_folders_in_drive(drive_id, user_id, user_email, walk)
        else:
            async def fetch(**params: object) -> dict:
                await self._get_fresh_datasource()
                return await self.drive_data_source.files_list(**params)

            async for files in iter_drive_pages(
                fetch,
                {
                    "driveId": drive_id,
                    "corpora": "drive",
                    "supportsAllDrives": True,
                    "includeItemsFromAllDrives": True,
                    "q": "trashed=false",
                    "pageSize": _DRIVE_LIST_PAGE_SIZE,
                    "fields": DRIVE_PERSONAL_SYNC_FILES_LIST_FIELDS,
                },
                "files",
                self.logger,
                walk,
            ):
                if files:
                    await self._consume_files(files, user_id, user_email, drive_id)
        if walk.stopped_on_repeat:
            raise GoogleDriveError(
                f"Google Drive repeated a page token while listing shared drive {drive_id}"
            )
        stored_point = await self.drive_delta_sync_point.read_sync_point(sync_key)
        hold = hold_again(stored_point) if self._sync_ledger.item_failures > failures_before else None
        if walk.incomplete or hold is not None:
            if walk.incomplete:  # a failed item is already in the ledger by id
                self._sync_ledger.note_incomplete()
            if hold:
                await self.drive_delta_sync_point.update_sync_point(sync_key, hold)
            self.logger.warning(
                "Listing of shared drive %s was incomplete; page token not saved, the next run lists it again",
                drive_id,
            )
            return
        await self.drive_delta_sync_point.update_sync_point(
            sync_key, {"pageToken": start_token, **released(stored_point)}
        )

    async def _sync_tracked_folders_in_drive(
        self, drive_id: str, user_id: str, user_email: str, walk: DrivePageWalk
    ) -> None:
        emitted: set = set()
        # fetch_folder_children walks each whole subtree, so the seeds cover every
        # tracked folder; a seed inside another seed is reached by that walk.
        for folder_id in sorted(self._folder_seed_ids):
            if folder_id in emitted:
                continue
            await self._get_fresh_datasource()
            try:
                meta = await self.drive_data_source.files_get(
                    fileId=folder_id,
                    supportsAllDrives=True,
                    fields=DRIVE_PERSONAL_SYNC_FILE_RESOURCE_FIELDS,
                )
            except HttpError as error:
                if error.resp.status in (
                    HttpStatusCode.NOT_FOUND.value,
                    HttpStatusCode.FORBIDDEN.value,
                ) and not is_retryable_403(error):
                    continue
                raise
            if (meta or {}).get("driveId") != drive_id:
                continue
            children: List[dict] = []
            async for batch in fetch_folder_children(
                folder_id,
                emitted,
                self._fresh_drive_data_source,
                fields=DRIVE_PERSONAL_SYNC_FILES_LIST_FIELDS,
                folder_drive_id=drive_id,
                walk=walk,
            ):
                children.extend(batch)
            emitted.add(folder_id)
            emitted.update(item.get("id") for item in children if item.get("id"))
            await self._consume_files([meta, *children], user_id, user_email, drive_id)

    async def _incremental_sync_shared_drive(
        self,
        drive_id: str,
        sync_key: str,
        page_token: str,
        user_id: str,
        user_email: str,
    ) -> None:
        self._sync_ledger.note_incremental()
        self._reading_feed = True
        failures_before = self._sync_ledger.item_failures
        current = page_token
        while True:
            await self._get_fresh_datasource()
            response = await self.drive_data_source.changes_list(
                pageToken=current,
                driveId=drive_id,
                pageSize=_DRIVE_LIST_PAGE_SIZE,
                includeRemoved=True,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
                fields=DRIVE_PERSONAL_SYNC_CHANGES_LIST_FIELDS,
            )
            if not isinstance(response, dict):
                self._sync_ledger.note_incomplete()
                return
            changes = [c for c in response.get("changes") or [] if isinstance(c, dict)]
            changes_ids = {
                change["file"]["id"]
                for change in changes
                if not change.get("removed") and (change.get("file") or {}).get("id")
            }
            files = []
            for change in changes:
                if change.get("changeType", "file") != "file":
                    continue
                file_metadata = change.get("file")
                removed = bool(change.get("removed"))
                trashed = bool(file_metadata and file_metadata.get("trashed"))
                if removed and not trashed and await self._still_open_elsewhere(change.get("fileId")):
                    continue
                if removed or trashed:
                    file_id = change.get("fileId") or (file_metadata or {}).get("id")
                    if file_id:
                        await self._handle_record_updates(
                            RecordUpdate(
                                record=None,
                                is_new=False,
                                is_updated=False,
                                is_deleted=True,
                                metadata_changed=False,
                                content_changed=False,
                                permissions_changed=False,
                                external_record_id=file_id,
                            )
                        )
                    continue
                if file_metadata and file_metadata.get("id"):
                    files.extend(
                        await self._apply_folder_scope_to_change(file_metadata, changes_ids)
                    )
            if files:
                await self._consume_files(files, user_id, user_email, drive_id)
            await self._keep_unread_children(sync_key)
            next_token = response.get("nextPageToken")
            new_start = response.get("newStartPageToken")
            if isinstance(next_token, str) and next_token:
                if next_token == current:
                    self._sync_ledger.note_incomplete()
                    return
                current = next_token
                continue
            if isinstance(new_start, str) and new_start:
                current = new_start
            break
        stored_point = await self.drive_delta_sync_point.read_sync_point(sync_key)
        if self._sync_ledger.item_failures > failures_before:
            hold = hold_again(stored_point)
            if hold is not None:
                await self.drive_delta_sync_point.update_sync_point(sync_key, hold)
                return
        if current and current != page_token:
            await self.drive_delta_sync_point.update_sync_point(
                sync_key, {"pageToken": current, **released(stored_point)}
            )

    # The sync's source metadata reads, prepared once per sync (``source_metadata``).
    _drive_metadata: DriveMetadata = HELD_DRIVE_METADATA

    def _with_metadata(self, source: GoogleDriveDataSource) -> GoogleDriveDataSource:
        """``source``, asking Drive for what the sync's metadata reads need where it needs it."""
        return source_metadata().drive_source(source, lambda: self._drive_metadata)

    async def _refresh_drive_metadata(self) -> None:
        """The sync's metadata reads, prepared with the scopes the reader names; none when they are not granted."""

        async def build(scopes: Sequence[str]) -> object:
            client = await GoogleClient.build_from_services(
                service_name="drivelabels",
                logger=self.logger,
                config_service=self.config_service,
                is_individual=True,
                version="v2",
                connector_instance_id=self.connector_id,
                delegated_scopes=list(scopes),
            )
            return client.get_client()

        self._drive_metadata = await source_metadata().drive_metadata(build, self.logger)

    async def run_sync(self) -> None:
        """One run. A run that could not read part of Drive does everything else it can, then fails, so it is
        recorded as failed and nothing it did not read is treated as deleted; a sign-in Google no longer
        accepts is reported to the user who connected it (DriveRunReport)."""
        self._sync_ledger = FullSyncLedger()
        report = DriveRunReport(personal=True, notify=self.notify, title=self._notification_title,
                                sync_point=self.drive_delta_sync_point, logger=self.logger)
        try:
            await self._run_sync_steps()
            await keep_failed_items_linked(
                self.data_entities_processor, self.connector_id, self._sync_ledger, self.logger
            )
        except Exception as e:
            report.note_failure(e)
            report.note_unreadable_folders(sorted(self._blocked_folder_ids | self._unseen_folder_ids))
            await report.finish(complete=False)
            raise
        report.note_unreadable_folders(sorted(self._blocked_folder_ids | self._unseen_folder_ids))
        complete = not self._sync_ledger.has_gaps
        await report.finish(complete=complete)
        if not complete:
            raise incomplete_run_error(self._sync_ledger)

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A run that left part of Drive unread must not have the links of what it did not see removed. Items it
        failed to read are kept as stored instead (keep_failed_items_linked)."""
        return FullSyncCoverage(complete=self._sync_ledger.unlink_safe)

    async def _run_sync_steps(self) -> None:

        self.logger.info("Starting sync for Google Drive Individual")

        self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, "drive", self.connector_id, self.logger
            )

        # Reset the folder scope on every run so filter edits, folder moves and new
        # subfolders at the source are re-resolved rather than served from last run.
        folder_ids_filter = self.sync_filters.get_value(SyncFilterKey.FOLDER_IDS)
        self._folder_seed_ids = set(folder_ids_filter or ())
        self._tracked_folder_ids = set(self._folder_seed_ids)
        self._parent_grant_cache = {}
        self._blocked_folder_ids = set()
        self._unseen_folder_ids = set()
        self._unlisted_scope = UnlistedScope()
        self._reading_feed = False
        self._sync_ledger = FullSyncLedger()
        self._shortcut_cache = {}
        await self._refresh_drive_metadata()
        self._member_drive_ids = set()
        if self._folder_seed_ids:
            self.logger.info(
                f"📁 Folder filter active with {len(self._folder_seed_ids)} seed folder(s)"
            )

        # Fetch app user
        fields = 'user(displayName,emailAddress,permissionId),storageQuota(limit,usage,usageInDrive)'
        await self._get_fresh_datasource()
        user_about = await self.drive_data_source.about_get(fields=fields)
        user = user_about.get("user") or {}
        await self.register_authenticated_source_user(
            user.get("emailAddress"), user.get("permissionId")
        )
        await self._create_app_user(user_about)

        # Create user personal drive
        display_name = f"Google Drive - {user.get('emailAddress')}"
        drive_info = await self.drive_data_source.files_get(
            fileId="root",
            supportsAllDrives=True,
            fields=DRIVE_PERSONAL_SYNC_FILE_RESOURCE_FIELDS,
        )
        drive_id = drive_info.get("id")

        if not drive_id:
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail="Failed to get drive ID"
            )
        await self._create_personal_record_group(
            user.get("permissionId"),
            user.get("emailAddress"),
            display_name,
            drive_id
        )

        # Member drives are known before My Drive sync so that feed can skip them.
        member_drives, member_drives_listed = await self._list_member_drives()
        self._member_drive_ids = {
            drive_id_value
            for drive in member_drives
            if (drive_id_value := drive.get("id"))
        }
        if not member_drives_listed:
            # Drives a partial listing left out keep their own feeds; without this the
            # My Drive feed would refile their changes under the personal drive.
            stored = await self.drive_delta_sync_point.read_sync_point(MEMBER_DRIVES_SYNC_POINT_KEY)
            raw_ids = stored.get("driveIds") if isinstance(stored, dict) else None
            if isinstance(raw_ids, list):
                self._member_drive_ids |= {i for i in raw_ids if isinstance(i, str) and i}

        await self._sync_user_personal_drive(drive_id=drive_id)
        await self._sync_member_shared_drives(
            member_drives,
            user.get("permissionId"),
            user.get("emailAddress"),
            listing_complete=member_drives_listed,
        )
        if self._blocked_folder_ids:
            # Files under a folder this user cannot list fail the folder filter
            # without being seen, so cleanup would read them as deleted.
            self._sync_ledger.note_incomplete()
        self._sync_ledger.see_kept_ancestors()
        await reconcile_unseen_records(
            self.data_entities_processor,
            self.connector_id,
            self._sync_ledger,
            self.logger,
        )

        self.logger.info("Sync completed for Google Drive Individual")

    async def _record_still_open(self, record: Record) -> bool:
        return await self._still_open_elsewhere(record.external_record_id)

    async def _still_open_elsewhere(self, file_id: str | None) -> bool:
        """Whether a file a shared drive's feed reported removed is still open to this account elsewhere.

        Drive reports `removed` when a file moved to another drive too. Its new place's feed files it, so
        deleting it here would lose it whenever that feed was read first. Any failure other than "not found"
        or a known refusal raises, so the drive's checkpoint stays and the change is read again.
        """
        if not file_id:
            return False
        await self._get_fresh_datasource()
        try:
            metadata = await self.drive_data_source.files_get(
                fileId=file_id, supportsAllDrives=True, fields="id, trashed"
            )
        except HttpError as e:
            if e.resp.status == HttpStatusCode.NOT_FOUND.value or is_permission_denied_403(e):
                return False
            raise
        return not metadata.get("trashed")

    async def run_incremental_sync(self) -> None:
        """Run incremental sync for Google Drive."""
        self.logger.info("run_incremental_sync not implemented for Google Drive")

    def handle_webhook_notification(self, notification: Dict) -> None:
        """Handle webhook notifications from Google Drive."""
        raise NotImplementedError("handle_webhook_notification is not yet implemented for Google Drive")

    async def cleanup(self) -> None:
        """Cleanup resources when shutting down the connector."""
        try:
            self.logger.info("Cleaning up Google Drive connector resources")

            await self._release_thread_lease()

            # Clear client and data source references
            if hasattr(self, 'drive_data_source') and self.drive_data_source:
                self.drive_data_source = None

            if hasattr(self, 'google_client') and self.google_client:
                self.google_client = None

            # Clear config
            self.config = None

            self.logger.info("Google Drive connector cleanup completed")

        except Exception as e:
            self.logger.error(f"❌ Error during cleanup: {e}")

    async def reindex_records(self, records: List[Record]) -> None:
        """Reindex records for Google Drive."""
        try:
            # Folder sharing may have changed since an earlier call cached it.
            self._parent_grant_cache = {}
            if not records:
                self.logger.debug("No records to reindex")
                return

            self.logger.debug(f"Starting reindex for {len(records)} Google Drive records")

            if not self.drive_data_source:
                self.logger.error("Drive data source not initialized. Call init() first.")
                raise Exception("Drive data source not initialized. Call init() first.")

            # Get user information
            fields = 'user(displayName,emailAddress,permissionId)'
            await self._get_fresh_datasource()
            user_about = await self.drive_data_source.about_get(fields=fields)
            user_id = user_about.get('user', {}).get('permissionId')
            user_email = user_about.get('user', {}).get('emailAddress')

            if not user_id or not user_email:
                self.logger.error("Failed to get user information")
                raise Exception("Failed to get user information")

            # Check records at source for updates
            org_id = self.data_entities_processor.org_id
            updated_records = []
            non_updated_records = []
            for record in records:
                try:
                    updated_record_data = await self._check_and_fetch_updated_record(org_id, record, user_id, user_email)
                    if updated_record_data:
                        updated_record, permissions = updated_record_data
                        updated_records.append((updated_record, permissions))
                    else:
                        non_updated_records.append(record)
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
                    continue

            # Update DB only for records that changed at source
            if updated_records:
                await self.data_entities_processor.on_new_records(updated_records)
                self.logger.debug(f"Updated {len(updated_records)} records in DB that changed at source")

            # Publish reindex events for non updated records
            if non_updated_records:
                await self.data_entities_processor.reindex_existing_records(non_updated_records)
                self.logger.debug(f"Published reindex events for {len(non_updated_records)} non updated records")
        except Exception as e:
            self.logger.error(f"Error during Google Drive reindex: {e}", exc_info=True)
            raise

    async def _check_and_fetch_updated_record(
        self, org_id: str, record: Record, user_id: str, user_email: str
    ) -> Optional[Tuple[Record, List[Permission]]]:
        """Fetch record from Google Drive and return data for reindexing if changed."""
        try:
            file_id = record.external_record_id
            record_group_id = record.external_record_group_id

            if not file_id:
                self.logger.warning(f"Missing file_id for record {record.id}")
                return None

            # Use record_group_id if available, otherwise use user_id (for personal drive)
            if not record_group_id:
                record_group_id = user_id

            # Fetch fresh file from Google Drive API
            try:
                await self._get_fresh_datasource()
                file_metadata = await self.drive_data_source.files_get(
                    fileId=file_id,
                    supportsAllDrives=True,
                    fields=DRIVE_PERSONAL_SYNC_FILE_RESOURCE_FIELDS,
                )
            except HttpError as e:
                if e.resp.status == HttpStatusCode.NOT_FOUND.value:
                    self.logger.warning(f"File {file_id} not found at source")
                    return None
                raise

            if not file_metadata:
                self.logger.warning(f"File {file_id} not found at source")
                return None

            # Use existing logic to detect changes and transform to FileRecord
            record_update = await self._process_drive_item(
                file_metadata,
                user_id,
                user_email,
                record_group_id,
                sharing_optional=True,
            )

            if not record_update or record_update.is_deleted:
                return None

            record_update.record.id = record.id
            # Only new content goes through the write path, which queues indexing for it. An
            # already-indexed record written that way is not queued again, so a rename is applied here
            # and the record is re-queued like any unchanged one.
            if record_update.content_changed:
                self.logger.debug(f"Record {file_id} has changed at source. Updating.")
                return (record_update.record, record_update.new_permissions)
            if record_update.is_updated:
                await self._handle_record_updates(record_update)

            return None

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error checking Google Drive record {record.id} at source: {e}")
            return None

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> FilterOptionsResponse:
        """Google Drive connector does not support dynamic filter options."""
        raise NotImplementedError("Google Drive connector does not support dynamic filter options")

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
    ) -> BaseConnector:
        """Create a new instance of the Google Drive connector."""
        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
