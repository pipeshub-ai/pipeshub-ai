import asyncio
import mimetypes
import time
import uuid

# from datetime import datetime
from collections.abc import Container
from datetime import datetime, timezone
from logging import Logger
from typing import AsyncGenerator, Dict, List, NoReturn, Optional, Tuple, Union

from aiolimiter import AsyncLimiter
from dropbox.exceptions import ApiError

# Dropbox SDK specific types
from dropbox.files import (
    DeletedMetadata,
    FileMetadata,
    FolderMetadata,
)
from dropbox.team_log import EventCategory
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

# Base connector and service imports
from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EntityRelations,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.address_policy import public_only_for_scope
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    oauth_app_not_linked_error,
)
from app.connectors.core.base.connector.source_user_listing import SourceUserListing
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
    ReindexSuperseded,
    members_with_grants,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    is_source_outage,
    not_downloadable,
    not_found_at_source,
    raise_for_stream_fetch,
    to_stream_error,
)
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
)
from app.connectors.core.constants import (
    CONNECTOR_EMAIL_IDENTITY_INFO,
    IconPaths,
)
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
    OAuthScopeConfig,
)
from app.connectors.core.registry.connector_builder import (
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterOperator,
    FilterType,
    IndexingFilterKey,
    SyncFilterKey,
    load_connector_filters,
)

# App-specific Dropbox client imports
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.dropbox.common.apps import DropboxApp
from app.connectors.sources.dropbox.deletes import (
    DeleteOutcome,
    apply_deleted_entry,
    apply_out_of_scope_entry,
    apply_replaced_entry,
    item_still_exists,
    recheck_owed_deletes,
)
from app.connectors.sources.dropbox.errors import (
    error_kind,
    is_auth_error,
    is_cursor_reset,
    log_unexpected,
    missing_scope,
)
from app.connectors.sources.dropbox.owed import OwedDeletes
from app.connectors.sources.dropbox.parents import ParentResolver
from app.connectors.sources.dropbox.paths import repath_descendants
from app.connectors.sources.dropbox.reconcile import remove_unlisted
from app.connectors.sources.dropbox.shared_folders import (
    SharedFolder,
    outside_namespace,
    parents_first,
    plan_shared_folders,
)
from app.connectors.sources.dropbox.sync_health import SyncHealth
from app.connectors.sources.dropbox.sync_notices import SyncNotices
from app.connectors.sources.dropbox.team_directory import (
    last_editor,
    read_team_members,
    space_owner,
    withdrawn,
)
from app.connectors.sources.dropbox.weblinks import WebLinks
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.ee.permission_sync.dropbox_access import DropboxGrants
from app.ee.permission_sync.dropbox_team import (
    DropboxPermissionsMixin,
    _next_cursor,
    member_grant_id,
)

# Model imports
from app.models.entities import (
    AppUser,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    SourcePerson,
    User,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import in_connector_trash
from app.sources.client.dropbox.dropbox_ import (
    DropboxClient,
    DropboxResponse,
    DropboxTokenConfig,
)
from app.sources.client.dropbox.endpoint import dropbox_api_base_url
from app.sources.external.dropbox.dropbox_ import DropboxDataSource
from app.utils.error_class import log_skipped_part
from app.utils.streaming import create_stream_record_response, stream_content

# from dropbox.team import GroupSelector



# How many members a delete's existence check asks: it runs only when the reporting
# member no longer sees the item, so it stays a handful of calls.
_MAX_MEMBERS_TO_ASK = 5
# How long a limited connector keeps its read of the limit, and of a creator who is not a team member, before reading again.
_LOOKUP_TTL_S = 300.0
# Members tried in turn for a stream; each costs one temporary-link call on a user-facing request.
_MAX_STREAM_CANDIDATES = 25
# Sync point holding the nested shared folders the last complete run planned.
_NESTED_FOLDERS_KEY = generate_record_sync_point_key(RecordType.DRIVE.value, "nested_shared_folders", "team")
_KEPT_RECORDS_PAGE = 1000

# Add these helper functions at the top of the file
def get_parent_path_from_path(path: str) -> Optional[str]:
    """Extracts the parent path from a file/folder path."""
    if not path or path == "/" or "/" not in path.lstrip("/"):
        return None  # Root directory has no parent path in this context
    parent_path = "/".join(path.strip("/").split("/")[:-1])
    return f"/{parent_path}" if parent_path else "/"

def get_file_extension(filename: str) -> Optional[str]:
    """Extracts the extension from a filename."""
    if "." in filename:
        parts = filename.split(".")
        if len(parts) > 1:
            return parts[-1].lower()
    return None

def get_mimetype_enum_for_dropbox(entry: Union[FileMetadata, FolderMetadata]) -> MimeTypes:
    """
    Determines the correct MimeTypes enum member for a Dropbox API entry.

    Args:
        entry: A FileMetadata or FolderMetadata object from the Dropbox SDK.

    Returns:
        The corresponding MimeTypes enum member.
    """
    # 1. Handle folders directly
    if isinstance(entry, FolderMetadata):
        return MimeTypes.FOLDER

    # 2. Handle files by guessing the type from the filename
    if isinstance(entry, FileMetadata):
        # The '.paper' extension is a special Dropbox file type. We can handle it explicitly
        # or let it fall through to the default binary type if not in the enum.
        if entry.name.endswith('.paper'):
             # Assuming .paper files are a form of web content.
             return MimeTypes.HTML

        # Use the mimetypes library to guess from the extension
        mime_type_str, _ = mimetypes.guess_type(entry.name)

        if mime_type_str:
            try:
                # 3. Attempt to convert the guessed string into our MimeTypes enum
                return MimeTypes(mime_type_str)
            except ValueError:
                # 4. If the guessed type is not in our enum (e.g., 'application/zip'),
                # fall back to the generic binary type.
                return MimeTypes.BIN

    # 5. Fallback for any unknown file type or if mimetypes fails
    return MimeTypes.BIN

# @dataclass
# class RecordUpdate:
#     """Track updates to a record"""
#     record: Optional[FileRecord]
#     is_new: bool
#     is_updated: bool
#     is_deleted: bool
#     metadata_changed: bool
#     content_changed: bool
#     permissions_changed: bool
#     old_permissions: Optional[List[Permission]] = None
#     new_permissions: Optional[List[Permission]] = None
#     external_record_id: Optional[str] = None

@ConnectorBuilder("Dropbox")\
    .in_group("Cloud Storage")\
    .with_description("Sync files and folders from Dropbox")\
    .with_categories(["Storage"])\
    .with_scopes([ConnectorScope.TEAM.value])\
    .with_auth([
        AuthBuilder.type(AuthType.OAUTH).oauth(
            connector_name="Dropbox",
            authorize_url="https://www.dropbox.com/oauth2/authorize",
            token_url="https://api.dropboxapi.com/oauth2/token",
            redirect_uri="connectors/oauth/callback/Dropbox",
            scopes=OAuthScopeConfig(
                personal_sync=[],
                team_sync=[
                    "account_info.read",
                    "files.content.read",
                    "files.metadata.read",
                    "file_requests.read",
                    "groups.read",
                    "members.read",
                    "sharing.read",
                    "sharing.write",
                    "team_data.member",
                    "team_data.team_space",
                    "team_info.read",
                    "events.read"
                ],
                agent=[]
            ),
            fields=[
                CommonFields.client_id("Dropbox App Console"),
                CommonFields.client_secret("Dropbox App Console")
            ],
            icon_path=IconPaths.connector_icon(Connectors.DROPBOX.value),
            app_group="Cloud Storage",
            app_description="OAuth application for accessing Dropbox API and team collaboration features",
            app_categories=["Storage"],
            token_access_type="offline"
        )
    ])\
    .with_info(CONNECTOR_EMAIL_IDENTITY_INFO)\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.DROPBOX.value))
        .add_documentation_link(DocumentationLink(
            "Dropbox App Setup",
            "https://developers.dropbox.com/oauth-guide",
            "setup"
        ))
        .add_documentation_link(DocumentationLink(
            'Pipeshub Documentation',
            'https://docs.pipeshub.com/connectors/dropbox/dropbox_teams',
            'pipeshub'
        ))
        .add_filter_field(CommonFields.modified_date_filter("Filter files and folders by modification date."))
        .add_filter_field(CommonFields.created_date_filter("Filter files and folders by creation date."))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .add_filter_field(CommonFields.file_extension_filter())
        .add_filter_field(FilterField(
            name="shared",
            display_name="Index Shared Items",
            filter_type=FilterType.BOOLEAN,
            category=FilterCategory.INDEXING,
            description="Enable indexing of shared items",
            default_value=True
        ))
        .with_webhook_config(True, ["file.added", "file.modified", "file.deleted"])
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .add_sync_custom_field(CommonFields.batch_size_field())
        .with_sync_support(True)
        .with_agent_support(True)
    )\
    .build_decorator()
class DropboxConnector(DropboxPermissionsMixin, BaseConnector):
    """
    Connector for synchronizing data from a Dropbox account.
    """

    current_user_id: Optional[str] = None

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
            DropboxApp(connector_id),
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

        self.connector_name = Connectors.DROPBOX
        self.connector_id = connector_id
        self.source_accounts = data_entities_processor.source_accounts(connector_id)



        # Initialize sync point for tracking record changes
        def _create_sync_point(sync_data_point_type: SyncDataPointType) -> SyncPoint:
            return SyncPoint(
                connector_id=self.connector_id,
                org_id=self.data_entities_processor.org_id,
                sync_data_point_type=sync_data_point_type,
                data_store_provider=self.data_store_provider
            )
        # Initialize sync points
        self.dropbox_cursor_sync_point = _create_sync_point(SyncDataPointType.RECORDS)
        self.user_sync_point = _create_sync_point(SyncDataPointType.USERS)
        self.user_group_sync_point = _create_sync_point(SyncDataPointType.GROUPS)

        self.data_source: Optional[DropboxDataSource] = None
        self.batch_size = 100
        self.max_concurrent_batches = 1 # set to 1 for now to avoid write write conflicts for small number of records
        self.rate_limiter = AsyncLimiter(50, 1)  # 50 requests per second
        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()
        # This run's shared folders, so a sharing event is re-read as the folder's syncer.
        self._shared_folder_plan: dict[str, SharedFolder] = {}
        self._health = SyncHealth()
        self._owed = OwedDeletes(self.dropbox_cursor_sync_point)
        self._web_links: WebLinks | None = None
        # Emails of the team's members, and of the people outside the team that this run granted something to.
        self._team_emails: set[str] = set()
        # This sync's member listing: a creator it lists is never linked to the admin's account.
        self._user_listing: SourceUserListing | None = None
        # The team_member_id of the admin the team token acts as, read at the start of each sync.
        self._authenticated_admin_id: str | None = None
        self._external_emails: set[str] = set()
        # Folders whose stored path changed in the page being written: (external id, old path, new path).
        self._moved_folders: list[tuple[str, str, str]] = []
        # Shared and team folders with no live record stored: listed from the start, not from a cursor.
        self._fresh_folders: set[str] = set()
        # Members whose status on the team list is suspended: Dropbox answers nothing as them. Invited members
        # are not among them; they have joined nothing, so they hold nothing.
        self._suspended_ids: set[str] = set()
        self._suspended_emails: set[str] = set()
        # Stored shared folders left as they are, because a suspended member holds them.
        self._kept_folders: set[str] = set()
        # Whether the last team list read was whole; True until one is read, so nothing is held back before it.
        self._team_list_complete = True
        # This run's members by account id, so a file's last editor is named as the member it is.
        self._people_by_account: dict[str, SourcePerson] = {}
        self._people_by_member: dict[str, SourcePerson] = {}

    async def init(self) -> bool:
        """Initializes the Dropbox client using credentials from the config service."""
        config = await self.config_service.get_config(
            f"/services/connectors/{self.connector_id}/config"
        )
        if not config:
            self.logger.error("Dropbox access token not found in configuration.")
            return False

        credentials_config = config.get("credentials")
        access_token = credentials_config.get("access_token")
        refresh_token = credentials_config.get("refresh_token")
        is_team = credentials_config.get("isTeam", True)

        auth_config = config.get("auth") or {}
        oauth_config_id = auth_config.get("oauthConfigId")

        if not oauth_config_id:
            self.logger.error(
                "Dropbox has no oauthConfigId in its auth config; it reads its "
                "client ID and secret only from a linked OAuth app."
            )
            raise oauth_app_not_linked_error()

        oauth_config = await self._fetch_oauth_config_by_id(
            oauth_config_id=oauth_config_id,
            connector_type=Connectors.DROPBOX.value,
            auth_config=auth_config,
        )

        if not oauth_config:
            self.logger.error(f"Linked OAuth app not found for Dropbox connector {self.connector_id}.")
            return False

        # Use credentials from OAuth config
        oauth_config_data = oauth_config.get("config", {})
        app_key = oauth_config_data.get("clientId") or oauth_config_data.get("client_id")
        app_secret = oauth_config_data.get("clientSecret") or oauth_config_data.get("client_secret")
        self.logger.info(f"Using linked OAuth app for Dropbox connector {self.connector_id}")

        try:
            config = DropboxTokenConfig(
                token=access_token,
                refresh_token=refresh_token,
                app_key=app_key,
                app_secret=app_secret
            )
            client = await DropboxClient.build_with_config(config, is_team=is_team)
            self.data_source = DropboxDataSource(client)
            if dropbox_api_base_url():
                self.logger.warning(
                    "Dropbox calls for this connector go to %s (DROPBOX_API_BASE_URL), not to Dropbox: "
                    "only a test deployment should set it.", dropbox_api_base_url()
                )
            self.logger.info("Dropbox client initialized successfully.")
            return True
        except Exception as e:
            log_unexpected(self.logger, f"Failed to initialize Dropbox client: {type(e).__name__}", e)
            return False

    async def _process_dropbox_entry(
        self, entry: Union[FileMetadata, FolderMetadata, DeletedMetadata],
         user_id: str, user_email: str,
          record_group_id: str,
          is_person_folder: bool,
          modified_after: Optional[datetime] = None,
          modified_before: Optional[datetime] = None,
          created_after: Optional[datetime] = None,
          created_before: datetime | None = None,
          *,
          parents: ParentResolver | None = None,
          force_members: bool = False,
    ) -> Optional[RecordUpdate]:
        """
        Turn one listed entry into the record to write, and say what changed.

        ``new_permissions`` is the file's own members as read from Dropbox, ``[]`` when Dropbox says the file has
        no explicit members, or None when they could not be read (the stored ones are then kept). A delete is
        applied here and gives None.
        """
        team_folder_id = record_group_id if not is_person_folder else None
        try:
            # A delete has no id, dates or extension to filter on.
            if isinstance(entry, DeletedMetadata):
                await self._apply_delete(entry.path_lower, user_id, record_group_id)
                if parents is not None:
                    parents.note_gone(entry.path_lower)
                return None

            in_date_range = self._pass_date_filters(
                entry, modified_after, modified_before, created_after, created_before
            )
            if not (in_date_range and self._pass_extension_filter(entry)):
                self.logger.debug(f"Skipping item {entry.name} (ID: {entry.id}): outside the sync filters.")
                self.progress.note_filtered("date" if not in_date_range else "extension")
                self._note_delete_outcome(await apply_out_of_scope_entry(
                    self.data_entities_processor, self.connector_id, entry.id, self.logger,
                ))
                return None

            existing_record = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, entry.id
            )
            is_file = isinstance(entry, FileMetadata)
            if in_connector_trash(existing_record):
                # Dropbox's answer for the id brings it back, not the entry alone: a listing can be older than the delete.
                # Asked as the member and in the namespace listed now: the file may have moved since it was stored.
                answer = await self.data_source.files_get_metadata(
                    entry.id, team_member_id=user_id, team_folder_id=team_folder_id,
                )
                exists = item_still_exists(answer) and answer.data.id == entry.id
                if exists is None:
                    # No gap in the listing: it holds the cursor, and no clean-up of the rest.
                    self._health.not_checked(entry.id, answer.error)
                else:
                    self._health.unchecked.pop(entry.id, None)
                if not exists:
                    return None
            if existing_record is None:
                # Another item stored at this path was replaced (deleted, and this one made in its place).
                outcome = await apply_replaced_entry(
                    self.data_entities_processor, self.connector_id, entry.path_lower, entry.id, record_group_id,
                    lambda record: self._team_item_still_exists(record, user_id), self.logger,
                )
                self._note_delete_outcome(outcome)

            if parents is not None:
                parent_external_record_id = await parents.parent_id(entry.path_lower)
            else:
                parent_external_record_id = await self._ask_parent_id(
                    get_parent_path_from_path(entry.path_lower), user_id, team_folder_id
                )

            if is_file:
                timestamp_ms = int(entry.server_modified.timestamp() * 1000)
                created_ms = int((getattr(entry, "client_modified", None) or entry.server_modified).timestamp() * 1000)
            elif existing_record is not None:
                # Folders carry no dates; keep the stored ones instead of moving them on every sync.
                timestamp_ms = existing_record.source_updated_at or existing_record.updated_at
                created_ms = existing_record.source_created_at or existing_record.created_at
            else:
                timestamp_ms = created_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

            weburl = await self._links().link_for(
                entry, stored=existing_record.weburl if existing_record else None,
                team_member_id=user_id, team_folder_id=team_folder_id,
            )

            file_record = FileRecord(
                id=existing_record.id if existing_record else str(uuid.uuid4()),
                record_name=entry.name,
                record_type=RecordType.FILE,
                record_group_type=RecordGroupType.DRIVE.value,
                external_record_group_id=record_group_id,
                external_record_id=entry.id,
                external_revision_id=entry.rev if is_file else None,
                # The processor sets the version: it moves on a content change only.
                version=0,
                origin=OriginTypes.CONNECTOR.value,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                created_at=created_ms,
                updated_at=timestamp_ms,
                source_created_at=created_ms,
                source_updated_at=timestamp_ms,
                weburl=weburl,
                parent_external_record_id=parent_external_record_id,
                # Lets the processor stand in a placeholder for a parent listed after its child.
                parent_record_type=RecordType.FILE if parent_external_record_id else None,
                size_in_bytes=entry.size if is_file else 0,
                is_file=is_file,
                extension=get_file_extension(entry.name) if is_file else None,
                path=entry.path_lower,
                mime_type=get_mimetype_enum_for_dropbox(entry),
                sha256_hash=entry.content_hash if is_file and hasattr(entry, 'content_hash') else None,
            )

            # A file keeps only the members invited on it; everything else is inherited
            # from its folder, its shared folder's record group, or the member's personal
            # group. Folders inside a namespace have no members of their own, and a
            # shared folder is a record group, not a record.
            new_permissions: list[Permission] | None = []
            if is_file:
                explicit = getattr(entry, "has_explicit_shared_members", None)
                if explicit is False and not force_members:
                    # Dropbox says the file has no members of its own: nothing to read.
                    new_permissions = DropboxGrants([], covered_emails=set())
                else:
                    try:
                        new_permissions = await self._convert_dropbox_permissions_to_permissions(
                            file_or_folder_id=entry.id, is_file=True, team_member_id=user_id,
                        )
                    except Exception as perm_ex:
                        self.logger.warning(f"Could not fetch permissions for {entry.name}: {type(perm_ex).__name__}")
                        new_permissions = None
                    if new_permissions is None:
                        self._health.skipped(f"members of {entry.path_lower}", "could not be read; stored access kept")
                if new_permissions:
                    self._note_grant_emails(new_permissions)
            # Unlicensed, no member is read, so Dropbox's own flag says whether the file is shared with members:
            # the shared-items indexing filter still applies to it.
            gated_shared = (
                is_file
                and getattr(entry, "has_explicit_shared_members", None) is True
                and await self._copies_no_source_access()
            )
            file_record.is_shared = bool(getattr(entry, "sharing_info", None)) or bool(new_permissions) or gated_shared
            # A role Dropbox does not tell is unknown, not "nobody": its stored link stays.
            not_told: list[str] = []
            editor = last_editor(entry, self._people_by_account) if is_file else None
            if editor is not None:
                file_record.last_modified_by = editor
            else:
                not_told.append(EntityRelations.LAST_MODIFIED_BY.value)
            own_space = bool(is_person_folder) and getattr(entry, "sharing_info", None) is None
            owner = space_owner(entry, record_group_id if own_space else None, self._people_by_member)
            if owner is not None:
                file_record.owners = [owner]
            elif own_space:
                # The space member still owns it; only the team list did not name them.
                not_told.append(EntityRelations.OWNED_BY.value)
            # Outside a member's own space the owner an earlier sync linked no longer holds (the item moved into a
            # shared or team folder), so that link goes; with no owner edge it reads as not known, never as nobody's.
            file_record.people_unknown = not_told
            file_record.inherit_permissions = True
            file_record.rewrite_permissions = new_permissions is not None

            if existing_record is not None and not is_file:
                stored_file = await self.data_entities_processor.get_file_record_by_id(existing_record.id)
                old_path = getattr(stored_file, "path", None)
                if old_path and old_path != entry.path_lower:
                    self._moved_folders.append((entry.id, old_path, entry.path_lower))

            metadata_changed = content_changed = False
            if existing_record is not None:
                metadata_changed = (
                    existing_record.record_name != entry.name
                    or existing_record.external_record_group_id != record_group_id
                    or existing_record.parent_external_record_id != parent_external_record_id
                    or getattr(existing_record, "path", entry.path_lower) != entry.path_lower
                )
                content_changed = is_file and existing_record.external_revision_id != entry.rev

            return RecordUpdate(
                record=file_record,
                # One restored in Dropbox is written as new: with no grants of its own while its members can't be read.
                is_new=existing_record is None or in_connector_trash(existing_record),
                is_updated=existing_record is not None,
                is_deleted=False,
                metadata_changed=metadata_changed,
                content_changed=content_changed,
                permissions_changed=new_permissions is not None,
                old_permissions=[],
                new_permissions=new_permissions,
                external_record_id=entry.id
            )
        except ReindexSuperseded:
            raise
        except Exception as ex:
            log_unexpected(self.logger, f"Error processing Dropbox entry {getattr(entry, 'id', entry.path_lower)}: {type(ex).__name__}", ex)
            self._health.skipped(f"entry {getattr(entry, 'path_lower', '?')}", error_kind(ex))
            return None

    async def _apply_delete(self, path_lower: str, member_id: str | None, record_group_id: str | None) -> None:
        outcome = await apply_deleted_entry(
            self.data_entities_processor, self.connector_id, path_lower,
            lambda record: self._team_item_still_exists(record, member_id), self.logger,
            record_group_id=record_group_id,
        )
        self._note_delete_outcome(outcome)

    def _note_delete_outcome(self, outcome: DeleteOutcome) -> None:
        """A delete Dropbox could not confirm is owed: the cursor moves on, and Dropbox lists the change only once."""
        if outcome.unsure_external_ids:
            self._owed.add(outcome.unsure_external_ids)
        if outcome.failed:
            self._health.skipped("a delete", "could not be written; it is tried again on the next run")

    def _note_grant_emails(self, permissions: list[Permission]) -> None:
        self._external_emails |= self._external_grant_emails(permissions)

    def _external_grant_emails(self, permissions: list[Permission]) -> set[str]:
        """Emails of the user grants held by people outside the team."""
        emails = {(p.email or "").lower() for p in permissions if p.entity_type == EntityType.USER}
        return {e for e in emails if e and e not in self._team_emails}

    def _links(self) -> WebLinks:
        if self._web_links is None or self._web_links.data_source is not self.data_source:
            self._web_links = WebLinks(self.data_source, self.logger)
        return self._web_links

    async def _stored_id_at(self, path_lower: str, record_group_id: str) -> str | None:
        for record in await self.data_entities_processor.get_records_by_file_path(self.connector_id, path_lower):
            if record.external_record_group_id == record_group_id:
                return record.external_record_id
        return None

    async def _ask_parent_id(self, parent_path: str | None, member_id: str | None,
                             team_folder_id: str | None) -> str | None:
        if not parent_path or parent_path == "/":
            return None
        metadata = await self.data_source.files_get_metadata(
            parent_path, team_member_id=member_id, team_folder_id=team_folder_id,
        )
        found = item_still_exists(metadata)
        if found is None:
            # Unknown is not "no parent": the entry would be written at the root and Dropbox lists it once.
            raise RuntimeError(f"could not read the parent folder {parent_path}: {error_kind(metadata.error)}")
        return metadata.data.id if found else None

    async def _team_item_still_exists(self, record: Record, member_id: str | None) -> bool | None:
        """Whether a deleted path's record still resolves by id for anyone who can open it.

        A member who leaves a shared folder sees a delete there while the owner
        keeps the item, so the id is asked as the reporting member first, then as
        each member the graph says can open the record or a folder above it, and
        the member whose sync wrote the record. Stops at the first that resolves.
        """
        members = await self._members_to_ask(record, member_id)
        if not members:
            # Nobody to ask is no answer: a delete is applied only on Dropbox's word.
            return None
        unknown = False
        # An id outside the member's home resolves only under its namespace's root: on the team member root
        # layout a team folder item asked from the member's default root is not_found even for its owner.
        group = record.external_record_group_id
        namespace = group if group and not group.startswith("dbmid:") else None
        for member in members:
            answer = item_still_exists(await self.data_source.files_get_metadata(
                path=record.external_record_id, team_member_id=member, team_folder_id=namespace,
            ))
            if answer:
                return True
            unknown = unknown or answer is None
        return None if unknown else False

    async def _members_to_ask(self, record: Record, member_id: str | None) -> list[str]:
        """The reporting member, the members who can open the record, and the member whose sync wrote it."""
        members = [member_id] if member_id else []
        # Not the limited connector's creator: a not_found from someone who may not see the folder confirms no delete.
        for member in await self._members_with_access(record, _MAX_MEMBERS_TO_ASK, reader_fallback=False):
            if member not in members:
                members.append(member)
        writer = record.external_record_group_id
        if writer and writer.startswith("dbmid:") and writer not in members:
            members.append(writer)
        return members

    async def _members_with_access(self, record: Record, limit: int, *, reader_fallback: bool = True) -> list[str]:
        """Team member ids to act as when reading a record: those the graph says can open it (``_stored_readers``),
        then, with ``reader_fallback``, for a connector limited to its creator, ``_members_for_limited``: one of the
        stored readers may no longer reach the file, and while unlicensed none is stored. When the stored readers name
        someone, a failed creator lookup is logged and they are still tried; with none, it raises."""
        members = await self._stored_readers(record, limit)
        if reader_fallback and await self._limited():
            try:
                fallback = await self._members_for_limited(record)
            except Exception as e:
                if not members:
                    raise
                self.logger.warning(f"Could not look up the creator of connector {self.connector_id}: {type(e).__name__}")
                fallback = []
            members += [m for m in fallback if m not in members]
        return members

    async def _stored_readers(self, record: Record, limit: int) -> list[str]:
        """Team member ids the graph says can open a record.

        Users granted on the record or a folder above it come first. Only when there
        is none, the members of the groups granted there are listed from Dropbox: a
        record shared through a group alone names no user.
        """
        members: list[str] = []
        for user in await self.data_entities_processor.get_users_with_permission_to_node(
            record.id, CollectionNames.RECORDS.value
        ):
            app_user = await self.data_entities_processor.get_app_user_by_email(user.email, self.connector_id) if user.email else None
            if app_user and app_user.is_active is not False and app_user.source_user_id not in members:
                members.append(app_user.source_user_id)
                if len(members) >= limit:
                    return members
        if members:
            return members
        for group in await self.data_entities_processor.get_groups_with_access_to_record(record):
            try:
                group_members = await self._fetch_group_members(group.source_user_group_id, group.name)
            except Exception as e:
                self.logger.warning(f"Could not list the members of group {group.name}: {type(e).__name__}")
                continue
            for group_member in group_members:
                profile = getattr(group_member, "profile", None)
                member_id = getattr(profile, "team_member_id", None)
                status = getattr(profile, "status", None)
                if not member_id or member_id in members or (status is not None and not status.is_active()):
                    continue
                members.append(member_id)
                if len(members) >= limit:
                    return members
        return members

    async def _limited(self) -> bool:
        """Whether this connector is limited to its creator (``accessLimit``): it then stores no grants or app users
        while unlicensed, so the graph names nobody to read a file as. A "limited" answer is kept for ``_LOOKUP_TTL_S``,
        not read on every download; "not limited" is read every time, so a limit written meanwhile is seen at once. A
        failed read answers no: the file is then not read as anyone, as before."""
        now = time.monotonic()
        limited_at = self.__dict__.get("_limited_at")
        if limited_at is not None and now - limited_at < _LOOKUP_TTL_S:
            return True
        try:
            limited = bool(await self.data_entities_processor.get_access_limit(self.connector_id))
        except Exception as e:
            self.logger.warning(f"Could not read whether connector {self.connector_id} is limited: {type(e).__name__}")
            return False
        if limited:
            self.__dict__["_limited_at"] = now
        return limited

    async def _members_for_limited(self, record: Record) -> list[str]:
        """Whom a limited connector reads a file as: in a member's own folder, that member (the one the sync read it
        as); elsewhere, the creator's own team member. A team folder the creator is not in stays unreadable."""
        folder = record.external_record_group_id
        if folder and folder.startswith("dbmid:"):
            return [folder]
        creator = await self._creator_member_id()
        return [creator] if creator else []

    async def _creator_member_id(self) -> str | None:
        """The active team member whose email is the connector creator's (in this org), or None. A hit is kept for the
        connector object; a miss for ``_LOOKUP_TTL_S``, then it is looked up again, since the creator may join the
        team or be reactivated. A failed read of the creator or of Dropbox raises."""
        if "_creator_member" in self.__dict__:
            return self.__dict__["_creator_member"]
        missed = self.__dict__.get("_creator_missed_at")
        if missed is not None and time.monotonic() - missed < _LOOKUP_TTL_S:
            return None
        failed = self.__dict__.get("_creator_failed")
        if failed is not None and time.monotonic() - failed[0] < _LOOKUP_TTL_S:
            # A failure, not a miss: raised again (a retryable stream error), never read as "nobody can open it".
            raise RuntimeError(failed[1])
        from dropbox.team import UserSelectorArg

        member_id: str | None = None
        creator = await self.data_entities_processor.get_connector_creator(self.connector_id)
        email = (creator or {}).get("email")
        if email:
            response = await self.data_source.team_members_get_info([UserSelectorArg.email(email)])
            if not response.success:
                # Remembered for the interval, so the next file does not ask Dropbox again; it raises the same error.
                message = f"Could not look up the connector creator's team member: {error_kind(response.error)}"
                self.__dict__["_creator_failed"] = (time.monotonic(), message)
                raise RuntimeError(message)
            for item in response.data or []:
                if not item.is_member_info():
                    continue
                profile = item.get_member_info().profile
                if profile.status.is_active():
                    member_id = profile.team_member_id
        if member_id:
            self.__dict__["_creator_member"] = member_id
        else:
            self.__dict__["_creator_missed_at"] = time.monotonic()
        return member_id

    async def _process_dropbox_items_generator(
        self, entries: List[Union[FileMetadata, FolderMetadata, DeletedMetadata]], user_id: str, user_email: str, record_group_id: str, is_person_folder: bool,
        modified_after: Optional[datetime] = None,
        modified_before: Optional[datetime] = None,
        created_after: Optional[datetime] = None,
        created_before: datetime | None = None,
        *,
        shared_folder_ids: frozenset[str] = frozenset(),
        parents: ParentResolver | None = None,
    ) -> AsyncGenerator[Tuple[Optional[FileRecord], List[Permission], RecordUpdate], None]:
        """
        Process Dropbox entries and yield records with their permissions.
        This allows non-blocking processing of large datasets.

        Entries of another shared folder (``shared_folder_ids``) are left out: that
        folder is a record group and its namespace is listed on its own.
        """
        namespace_id = None if is_person_folder else record_group_id
        if parents is not None:
            # A page may list a child before its folder.
            for entry in entries:
                if isinstance(entry, FolderMetadata) and not outside_namespace(entry, namespace_id, shared_folder_ids):
                    parents.note_folder(entry.path_lower, entry.id)
        for entry in entries:
            try:
                if outside_namespace(entry, namespace_id, shared_folder_ids):
                    await self._drop_mount_record(entry, record_group_id)
                    continue
                record_update = await self._process_dropbox_entry(
                    entry, user_id, user_email, record_group_id, is_person_folder,
                    modified_after=modified_after,
                    modified_before=modified_before,
                    created_after=created_after,
                    created_before=created_before,
                    parents=parents,
                )
                if record_update and record_update.record:
                    files_disabled = not self.indexing_filters.is_enabled(IndexingFilterKey.FILES, default=True)
                    shared_disabled = record_update.record.is_shared and not self.indexing_filters.is_enabled(IndexingFilterKey.SHARED, default=True)
                    if files_disabled or shared_disabled:
                        record_update.record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

                    yield (record_update.record, record_update.new_permissions or [], record_update)
                await asyncio.sleep(0)
            except Exception as e:
                log_unexpected(self.logger, f"Error processing item in generator: {type(e).__name__}", e)
                self._health.skipped(f"entry {getattr(entry, 'path_lower', '?')}", error_kind(e))
                continue

    def _pass_date_filters(
        self,
        entry: Union[FileMetadata, FolderMetadata, DeletedMetadata],
        modified_after: Optional[datetime] = None,
        modified_before: Optional[datetime] = None,
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None
    ) -> bool:
        """
        Returns True if entry PASSES filters (should be kept)

        Note: Dropbox only provides `server_modified` (modification date) for files.
        For `client_modified` (creation/upload date), we use it as the "created" date.
        Folders don't have date metadata, so they are never filtered out.

        Args:
            entry: The Dropbox file/folder metadata
            modified_after: Skip files modified before this date
            modified_before: Skip files modified after this date
            created_after: Skip files created before this date
            created_before: Skip files created after this date

        Returns:
            False if the entry should be skipped, True otherwise
        """
        # Folders don't have date metadata - never filter them out
        if not isinstance(entry, FileMetadata):
            return True

        # No filters applied
        if not any([modified_after, modified_before, created_after, created_before]):
            return True

        # Get the dates from the entry
        # server_modified = last time the file was modified on Dropbox
        # client_modified = modification time set by the desktop client when file was added
        server_modified = entry.server_modified
        client_modified = getattr(entry, 'client_modified', None)

        # Ensure timezone awareness for comparison
        if server_modified and server_modified.tzinfo is None:
            server_modified = server_modified.replace(tzinfo=timezone.utc)
        if client_modified and client_modified.tzinfo is None:
            client_modified = client_modified.replace(tzinfo=timezone.utc)

        # Apply modified date filters (using server_modified)
        if server_modified:
            if modified_after and server_modified < modified_after:
                self.logger.debug(f"Skipping {entry.name}: modified {server_modified} before cutoff {modified_after}")
                return False
            if modified_before and server_modified > modified_before:
                self.logger.debug(f"Skipping {entry.name}: modified {server_modified} after cutoff {modified_before}")
                return False

        # Apply created date filters (using client_modified as proxy for creation date)
        # If client_modified is not available, fall back to server_modified
        created_date = client_modified or server_modified
        if created_date:
            if created_after and created_date < created_after:
                self.logger.debug(f"Skipping {entry.name}: created {created_date} before cutoff {created_after}")
                return False
            if created_before and created_date > created_before:
                self.logger.debug(f"Skipping {entry.name}: created {created_date} after cutoff {created_before}")
                return False

        return True

    def _pass_extension_filter(self, entry: Union[FileMetadata, FolderMetadata, DeletedMetadata]) -> bool:
        """
        Checks if the Dropbox entry passes the configured file extensions filter.

        For MULTISELECT filters:
        - Operator IN: Only allow files with extensions in the selected list
        - Operator NOT_IN: Allow files with extensions NOT in the selected list

        Folders and deleted items always pass this filter to maintain directory structure.

        Args:
            entry: The Dropbox file/folder/deleted metadata

        Returns:
            True if the entry passes the filter (should be kept), False otherwise
        """
        # 1. ALWAYS Allow Folders and Deleted items
        # We must sync folders regardless of extension to ensure the directory structure
        # exists for any files that might be inside them.
        # Deleted items should pass through so deletions are processed.
        if not isinstance(entry, FileMetadata):
            return True

        # 2. Get the extensions filter
        extensions_filter = self.sync_filters.get(SyncFilterKey.FILE_EXTENSIONS)

        # If no filter configured or filter is empty, allow all files
        if extensions_filter is None or extensions_filter.is_empty():
            return True

        # 3. Get the file extension from the entry name
        # The extension is stored without the dot (e.g., "pdf", "docx")
        file_extension = None
        if entry.name and "." in entry.name:
            file_extension = entry.name.rsplit(".", 1)[-1].lower()

        # 4. Handle files without extensions
        if file_extension is None:
            operator = extensions_filter.get_operator()
            operator_str = operator.value if hasattr(operator, 'value') else str(operator)
            return operator_str == FilterOperator.NOT_IN

        # 5. Get the list of extensions from the filter value
        allowed_extensions = extensions_filter.value
        if not isinstance(allowed_extensions, list):
            return True  # Invalid filter value, allow the file

        # Normalize extensions (lowercase, without dots)
        normalized_extensions = [ext.lower().lstrip(".") for ext in allowed_extensions]

        # 6. Apply the filter based on operator
        operator = extensions_filter.get_operator()
        operator_str = operator.value if hasattr(operator, 'value') else str(operator)

        if operator_str == FilterOperator.IN:
            # Only allow files with extensions in the list
            return file_extension in normalized_extensions
        elif operator_str == FilterOperator.NOT_IN:
            # Allow files with extensions NOT in the list
            return file_extension not in normalized_extensions

        # Unknown operator, default to allowing the file
        return True

    def _get_date_filters(self) -> Tuple[Optional[datetime], Optional[datetime], Optional[datetime], Optional[datetime]]:
        """
        Extract date filter values from sync_filters.

        Returns:
            Tuple of (modified_after, modified_before, created_after, created_before)
        """
        modified_after: Optional[datetime] = None
        modified_before: Optional[datetime] = None
        created_after: Optional[datetime] = None
        created_before: Optional[datetime] = None

        # Get modified date filter
        modified_date_filter = self.sync_filters.get(SyncFilterKey.MODIFIED)
        if modified_date_filter and not modified_date_filter.is_empty():
            after_iso, before_iso = modified_date_filter.get_datetime_iso()
            if after_iso:
                modified_after = datetime.fromisoformat(after_iso).replace(tzinfo=timezone.utc)
                self.logger.debug(f"Applying modified date filter: after {modified_after}")
            if before_iso:
                modified_before = datetime.fromisoformat(before_iso).replace(tzinfo=timezone.utc)
                self.logger.debug(f"Applying modified date filter: before {modified_before}")

        # Get created date filter
        created_date_filter = self.sync_filters.get(SyncFilterKey.CREATED)
        if created_date_filter and not created_date_filter.is_empty():
            after_iso, before_iso = created_date_filter.get_datetime_iso()
            if after_iso:
                created_after = datetime.fromisoformat(after_iso).replace(tzinfo=timezone.utc)
                self.logger.debug(f"Applying created date filter: after {created_after}")
            if before_iso:
                created_before = datetime.fromisoformat(before_iso).replace(tzinfo=timezone.utc)
                self.logger.debug(f"Applying created date filter: before {created_before}")

        return modified_after, modified_before, created_after, created_before

    # Update the _permissions_equal method (fix the comparison logic)

    def _permissions_equal(self, old_perms: List[Permission], new_perms: List[Permission]) -> bool:
        """
        Compare two lists of permissions to detect changes.
        """
        if not old_perms and not new_perms:
            return True
        if not old_perms or not new_perms:  # One is empty, the other is not
            return False
        if len(old_perms) != len(new_perms):
            return False

        # Create sets of permission tuples for comparison
        # Include all relevant fields that would indicate a permission change
        old_set = {(p.external_id, p.type.value, p.entity_type.value) for p in old_perms}
        new_set = {(p.external_id, p.type.value, p.entity_type.value) for p in new_perms}

        return old_set == new_set


    async def _process_users_in_batches(self, users: List[User]) -> None:
        """
        Process users in concurrent batches for improved performance.

        Args:
            users: List of users to process
        """
        try:
            # Get all active users
            all_active_users = await self.data_entities_processor.get_all_active_users()
            active_user_emails = {active_user.email.lower() for active_user in all_active_users}


            # Only an active member can open anything; a suspended member's calls are refused.
            users_to_sync = [
                user for user in users
                if user.email and user.email.lower() in active_user_emails
                and getattr(user, "is_active", True) is not False
            ]

            self.logger.info(f"Processing {len(users_to_sync)} active users out of {len(users)} total users")

            suspended = [user for user in users if getattr(user, "source_user_id", None) in self._suspended_ids]
            self._suspended_emails = {user.email.lower() for user in suspended if user.email}
            plan = await self._plan_shared_folders(users_to_sync)
            self._shared_folder_plan = plan
            await self._sync_shared_folder_groups(plan)
            nested = await self._relist_parents_of_new_nested_folders(plan)
            assigned: dict[str, list[str]] = {}
            for folder in plan.values():
                assigned.setdefault(folder.syncer, []).append(folder.folder_id)
            known_shared_folders = frozenset(plan)

            # Process users in concurrent batches
            self.progress.set_units("user", 0, len(users_to_sync))
            for i in range(0, len(users_to_sync), self.max_concurrent_batches):
                batch = users_to_sync[i:i + self.max_concurrent_batches]

                # Run sync for batch of users concurrently
                sync_tasks = [
                    self._run_sync_with_yield(
                        user.source_user_id, user.email,
                        tuple(assigned.get(user.source_user_id, ())), known_shared_folders,
                    )
                    for user in batch
                ]

                for user, result in zip(batch, await asyncio.gather(*sync_tasks, return_exceptions=True)):
                    if isinstance(result, BaseException):
                        # The member's Dropbox id, not their email; the error's type and frames, not its text.
                        log_unexpected(self.logger, f"Sync of Dropbox member {user.source_user_id} failed", result)
                        self._health.skipped(f"files of Dropbox member {user.source_user_id}", error_kind(result))
                # Counted before the auth check below: these users were attempted.
                self.progress.advance_units("user", len(batch))
                if self._health.auth_error is not None:
                    return

                # Small delay between batches to prevent overwhelming the API
                await asyncio.sleep(1)

            for user in suspended:
                try:
                    await self._keep_stored_group(user.source_user_id)
                except Exception as e:
                    self.logger.warning(f"Could not keep the stored files of suspended member {user.source_user_id}: {type(e).__name__}")
                    self._health.skipped(f"stored files of suspended member {user.source_user_id}", error_kind(e))
            await self._drop_vanished_shared_folders(plan)
            if self._health.source_read:
                await self.dropbox_cursor_sync_point.update_sync_point(
                    _NESTED_FOLDERS_KEY, sync_point_data={"ids": sorted(nested)}
                )
            self.logger.info("Completed processing all user batches")

        except Exception as e:
            self.logger.debug(f"Error processing users in batches: {type(e).__name__}")
            raise



    async def _keep_stored_group(self, external_group_id: str) -> None:
        """Note a record group and its stored records as seen by a full sync in progress, so the unlink after it
        leaves them and their links alone.

        Dropbox refuses every call made as a suspended member, so their home cannot be listed, yet what they
        shared stays shared (Dropbox Help: "sharing relationships remain intact"). It stays as stored. A read
        that fails raises.
        """
        if self.data_entities_processor.full_sync_running(self.connector_id) is not True:
            return
        await self.data_entities_processor.note_kept_record_group(self.connector_id, external_group_id)
        after_key: str | None = None
        while True:
            page = await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, external_group_id, _KEPT_RECORDS_PAGE, after_key,
            )
            self.data_entities_processor.note_kept_records(self.connector_id, [record.id for record in page])
            if len(page) < _KEPT_RECORDS_PAGE:
                return
            after_key = page[-1].id

    async def _held_by_suspended_member(self, external_group_id: str, live: Container[str]) -> bool:
        """Whether the stored grants of a record group, or of a stored group it inherits from, name a suspended
        member, directly or as a member of a stored group they are given to.

        A nested folder's stored grants leave out the members it inherits, so the folders above it are read too,
        up to the first one in ``live`` (this run's plan): an active member lists that one, and would list a
        child that inherits from it too, so a child missing from every list is gone. A read that fails raises.
        """
        if not self._suspended_emails:
            return False
        seen: set[str] = set()
        while external_group_id and external_group_id not in seen:
            if external_group_id in self._kept_folders:
                return True
            seen.add(external_group_id)
            group = await self.data_entities_processor.get_record_group_by_external_id(
                self.connector_id, external_group_id
            )
            if group is None:
                return False
            users = await self.data_entities_processor.get_users_with_permission_to_node(
                group.id, CollectionNames.RECORD_GROUPS.value, raise_on_error=True,
            )
            if any(user.email and user.email.lower() in self._suspended_emails for user in users):
                return True
            if await self._granted_to_group_with_suspended_member(group.id):
                return True
            parent = group.parent_external_group_id
            if not parent or parent in live or not await self.data_entities_processor.inheritance_when_unreadable(
                CollectionNames.RECORD_GROUPS.value, group.id,
            ):
                return False
            external_group_id = parent
        return False

    async def _granted_to_group_with_suspended_member(self, record_group_id: str) -> bool:
        """Whether a stored group granted the record group has a suspended member: one who holds the folder
        through a Dropbox group grant has no grant of their own. A read that fails raises."""
        for user_group in await self.data_entities_processor.get_groups_with_permission_to_node(
            record_group_id, CollectionNames.RECORD_GROUPS.value, raise_on_error=True,
        ):
            members = await self.data_entities_processor.get_users_with_permission_to_node(
                user_group.id, CollectionNames.GROUPS.value, raise_on_error=True,
            )
            if any(user.email and user.email.lower() in self._suspended_emails for user in members):
                return True
        return False

    async def _keep_shared_folder(self, folder_id: str, name: str, live: Container[str]) -> bool:
        """Whether a stored shared folder the plan would delete stays as stored; if so, it is noted kept.

        A suspended member may be the one who lists or has mounted it, and nothing can be read as them, so a
        folder they hold cannot be checked. When the grants cannot be read the folder is kept and the run is
        incomplete.
        """
        try:
            if not await self._held_by_suspended_member(folder_id, live):
                return False
            self.logger.debug(f"Shared folder '{name}' ({folder_id}) is held by a suspended member; keeping it as stored")
            self._kept_folders.add(folder_id)
            await self._keep_stored_group(folder_id)
        except Exception as e:
            self.logger.warning(f"Could not check whether a suspended member holds shared folder '{name}' ({folder_id}): {type(e).__name__}")
            self._health.skipped(f"whether a suspended member holds shared folder {name}", error_kind(e))
            self._kept_folders.add(folder_id)
        return True

    async def _relist_parents_of_new_nested_folders(self, plan: dict[str, SharedFolder]) -> set[str]:
        """List from the start the parent of every nested folder no earlier run planned; return the nested ids.

        Until then the parent listed that folder's mount point and contents as its own (a folder that just
        stopped inheriting, or one an older version never planned). Its cursor reports no change for them, so
        only a listing from the start removes that copy. The nested folders already seen are remembered, so an
        empty one (which never has records) does not relist its parent on every run.
        """
        nested = {folder.folder_id for folder in plan.values() if folder.parent_id in plan}
        known = set((await self.dropbox_cursor_sync_point.read_sync_point(_NESTED_FOLDERS_KEY)).get("ids") or [])
        for folder_id in nested - known:
            self._fresh_folders.add(plan[folder_id].parent_id)
        return nested

    async def _plan_shared_folders(self, users: list[AppUser]) -> dict[str, SharedFolder]:
        """The team's shared folders, from every member's list, each with the member who lists it."""
        listings: dict[str, list] = {}
        for user in users:
            entries = await self._list_shared_folders(user.source_user_id)
            if entries is not None:
                listings[user.source_user_id] = entries
            else:
                self._health.skipped(f"shared folders of Dropbox member {user.source_user_id}", "could not be listed")
        plan = plan_shared_folders(listings)
        # A member whose list could not be read, or who is on a page of the team list that could not be read,
        # may be the one who has a folder in their Dropbox.
        self._plan_complete = len(listings) == len(users) and self._team_list_complete
        self._folder_metadata: dict[str, DropboxResponse] = {}
        if self._plan_complete:
            await self._drop_unmounted_shared_folders(plan)
        await self._resolve_parents(plan)
        return plan

    async def _resolve_parents(self, plan: dict[str, SharedFolder]) -> None:
        """Read the parent of every folder listed inside a team folder without one.

        Until it is known, the folder's group is not rewritten: written as a top-level
        folder it would drop the members it inherits.
        """
        self._parent_unknown: set[str] = set()
        for folder in [folder for folder in plan.values() if folder.parent_unknown]:
            response = await self._shared_folder_metadata(folder)
            if not response.success:
                self.logger.warning(f"Could not read where shared folder '{folder.name}' ({folder.folder_id}) sits: "
                                    f"{error_kind(response.error)}")
                self._health.skipped(f"parent of shared folder {folder.name}", "could not be read; stored folder kept")
                self._parent_unknown.add(folder.folder_id)
                continue
            inheritance = getattr(getattr(response.data, "access_inheritance", None), "_tag", None) or folder.inheritance
            folder.set_parent(getattr(response.data, "parent_shared_folder_id", None), inheritance)

    async def _drop_vanished_shared_folders(self, plan: dict[str, SharedFolder]) -> None:
        """Delete the stored shared and team folders that no synced member can open any more.

        A folder that was unshared, archived (team folders), deleted, or left by every synced member is in no
        member's ``sharing/list_folders``. Only a complete answer counts: every synced member's list read, and
        the team's member list read whole; otherwise nothing is removed. A suspended member's list cannot be
        read, and what they shared stays shared, so a folder they hold stays as stored.
        """
        if not getattr(self, "_plan_complete", False) or not self._health.source_read:
            return
        stored = await self.data_entities_processor.get_nodes_by_filters(
            CollectionNames.RECORD_GROUPS.value, {"connectorId": self.connector_id},
            ["externalGroupId", "description", "groupName"], raise_on_error=True,
        )
        for group in stored:
            external_id = group.get("externalGroupId")
            if group.get("description") not in ("Shared Folder", "Team Folder") or not external_id or external_id in plan:
                continue
            if external_id in self._kept_folders or await self._keep_shared_folder(external_id, group.get("groupName"), plan):
                continue
            self.logger.debug(f"Shared folder '{group.get('groupName')}' ({external_id}) is gone for every synced member; deleting it")
            await self.data_entities_processor.on_record_group_deleted(
                external_group_id=external_id, connector_id=self.connector_id, trash_live_records=True,
            )

    async def _drop_unmounted_shared_folders(self, plan: dict[str, SharedFolder]) -> None:
        """Leave out, and delete, the shared folders no member has in their Dropbox.

        A deleted shared folder stays in ``sharing/list_folders``, with no path for
        anyone, and its namespace still lists its files as live; Dropbox has no
        deleted flag for it. Team folders are synced from the team folder list. A suspended member's Dropbox
        cannot be read, and what they shared stays shared, so a folder they hold is left out but stays as stored.
        """
        gone = []
        for folder in plan.values():
            if folder.mounted or folder.is_team_folder:
                continue
            # A folder inside a team folder has no path on the team member root layout, members or not: it is
            # reached through the team folder, so having no path does not mean it is gone. Its own id does.
            if folder.inside_team_folder and not await self._deleted_inside_team_folder(folder):
                continue
            gone.append(folder)
        for folder in gone:
            del plan[folder.folder_id]
        for folder in gone:
            # Inside a team folder, Dropbox itself said the folder was deleted.
            if not folder.inside_team_folder and await self._keep_shared_folder(folder.folder_id, folder.name, plan):
                continue
            try:
                stored = await self.data_entities_processor.get_record_group_by_external_id(
                    self.connector_id, folder.folder_id
                )
                if stored is not None:
                    self.logger.debug(f"Shared folder '{folder.name}' ({folder.folder_id}) is in no member's Dropbox; deleting it")
                    await self.data_entities_processor.on_record_group_deleted(
                        external_group_id=folder.folder_id, connector_id=self.connector_id, trash_live_records=True,
                    )
            except Exception as e:
                log_unexpected(self.logger, f"Could not delete shared folder '{folder.name}' ({folder.folder_id}): {type(e).__name__}", e)

    async def _deleted_inside_team_folder(self, folder: SharedFolder) -> bool:
        """Whether Dropbox says a shared folder inside a team folder was deleted: its folder id is not_found.

        Its namespace still lists the files after the delete, and ``sharing/get_folder_metadata`` still answers,
        so the folder's own id is the only sign. ``sharing/list_folders`` leaves that id out; the folder's metadata
        has it. Without an answer the folder is kept.
        """
        metadata = await self._shared_folder_metadata(folder)
        item_id = getattr(metadata.data, "folder_id", None) if metadata.success else None
        answer = item_still_exists(await self.data_source.files_get_metadata(
            path=item_id, team_member_id=folder.syncer, team_folder_id=folder.folder_id,
        )) if item_id else None
        if answer is None:
            self.logger.warning(f"Could not check whether shared folder '{folder.name}' ({folder.folder_id}) "
                                "still exists; keeping it")
        return answer is False

    async def _shared_folder_metadata(self, folder: SharedFolder) -> DropboxResponse:
        """``sharing/get_folder_metadata`` as the folder's syncer, read once per run."""
        cache = getattr(self, "_folder_metadata", {})
        if folder.folder_id not in cache:
            cache[folder.folder_id] = await self.data_source.sharing_get_folder_metadata(
                shared_folder_id=folder.folder_id, team_member_id=folder.syncer
            )
        return cache[folder.folder_id]

    async def _list_shared_folders(self, member_id: str) -> list | None:
        """A member's shared folders, every page; None when Dropbox could not be read."""
        response = await self.data_source.sharing_list_folders(team_member_id=member_id)
        if not response.success:
            self.logger.warning(f"Could not list the shared folders of {member_id}: {error_kind(response.error)}")
            if is_auth_error(response.error):
                self._health.auth_failed(response.error)
            return None
        entries = list(response.data.entries)
        cursor = _next_cursor(response.data)
        while cursor:
            response = await self.data_source.sharing_list_folders_continue(cursor, team_member_id=member_id)
            if not response.success:
                self.logger.warning(f"Could not list every shared folder of {member_id}: {error_kind(response.error)}")
                return None
            entries.extend(response.data.entries)
            cursor = _next_cursor(response.data)
        return entries

    async def _sync_shared_folder_groups(self, plan: dict[str, SharedFolder]) -> None:
        """Write each shared folder as a record group under its own name, granted to its members.

        Members are read every time, in place of the stored grants: a member who left
        can no longer read the folder, so the event that says so can't be relied on.
        Team folders are written the same way: their members come from the same call,
        which needs no team-content permission (team/team_folder/list needs
        team_data.content.read, which the connector does not ask for).
        """
        for folder in parents_first(plan):
            if folder.folder_id in getattr(self, "_parent_unknown", set()):
                continue
            try:
                if not await self.data_entities_processor.get_records_in_record_group(
                    self.connector_id, folder.folder_id, 1
                ):
                    self._fresh_folders.add(folder.folder_id)
                grants = await self._shared_folder_members(folder.folder_id, folder.syncer)
                if grants is None:
                    self._health.skipped(f"members of shared folder {folder.name}", "could not be read; stored access kept")
                else:
                    self._note_grant_emails(grants)
                record_group = RecordGroup(
                    name=folder.name,
                    org_id=self.data_entities_processor.org_id,
                    external_group_id=folder.folder_id,
                    parent_external_group_id=folder.parent_id,
                    description="Team Folder" if folder.is_team_folder else "Shared Folder",
                    connector_name=self.connector_name,
                    connector_id=self.connector_id,
                    group_type=RecordGroupType.DRIVE,
                    inherit_permissions=folder.inherits,
                )
                await self.data_entities_processor.on_new_record_groups([(record_group, grants)])
            except Exception as e:
                log_unexpected(self.logger, f"Could not write shared folder '{folder.name}' ({folder.folder_id}): {type(e).__name__}", e)
                self._health.skipped(f"shared folder {folder.name}", error_kind(e))

    async def _refresh_shared_folder(self, folder_id: str, event_member_id: str) -> None:
        """Re-read one shared folder's name, place and members after a sharing event on it.

        It is read as the member who lists it this run: the event's member may be the
        one who just left. A folder this run did not list (shared since) has only them.
        """
        planned = self._shared_folder_plan.get(folder_id)
        member_id = planned.syncer if planned else event_member_id
        response = await self.data_source.sharing_get_folder_metadata(shared_folder_id=folder_id, team_member_id=member_id)
        if not response.success:
            # Nothing reads it again before a full sync, so access that was removed stays: it alerts.
            self.logger.error(
                f"Could not read shared folder {folder_id} as {member_id} after a sharing event, so its stored "
                f"grants stay until a full sync re-reads its members: {error_kind(response.error)}"
            )
            return
        await self._sync_shared_folder_groups(plan_shared_folders({member_id: [response.data]}))

    async def _drop_mount_record(self, entry: object, record_group_id: str) -> None:
        """Remove a record an earlier sync wrote for a shared folder's mount point; the folder is a record group now.

        A folder that becomes a shared folder (shared, or its inherited access removed) is listed in its parent
        under a new id at the same path, while its old id becomes the shared folder's own and still resolves
        (dbx-audit/live, 2026-10-29). So the folder record stored at that path in this listing's group goes too:
        left behind, it stays in the parent, open to the parent's members.
        """
        info = getattr(entry, "sharing_info", None)
        if not isinstance(entry, FolderMetadata) or not getattr(info, "shared_folder_id", None):
            return
        stale = {}
        stored = await self.data_entities_processor.get_record_by_external_id(self.connector_id, entry.id)
        if stored is not None:
            stale[stored.id] = stored
        for record in await self.data_entities_processor.get_records_by_file_path(self.connector_id, entry.path_lower):
            if record.external_record_group_id == record_group_id:
                stale[record.id] = record
        for record_id in stale:
            await self.data_entities_processor.on_record_deleted(record_id=record_id)

    async def _run_sync_with_yield(
        self, user_id: str, user_email: str,
        shared_folder_ids: tuple[str, ...] = (), known_shared_folders: frozenset[str] = frozenset(),
    ) -> None:
        """
        Synchronizes Dropbox files for a given user using the cursor-based approach.

        The member's personal folder (root) and each shared folder this member lists for
        the team are listed separately, each with its own cursor.

        Args:
            user_id: The Dropbox team member ID of the user to sync.
            user_email: The email of the user to sync.
        """
        self.logger.debug(f"Starting Dropbox sync with yield for member {user_id}")
        self.logger.debug(f"Will sync {len(shared_folder_ids)} shared folder(s) as {user_id}")
        for folder_id in [None, *shared_folder_ids]:
            await self._sync_namespace(user_id, user_email, folder_id, known_shared_folders)
            if self._health.auth_error is not None:
                return
        self.logger.debug(f"Completed all Dropbox sync loops for user {user_id}")

    async def _sync_namespace(
        self, user_id: str, user_email: str, folder_id: str | None, known_shared_folders: frozenset[str],
    ) -> None:
        """List one namespace (a member's home, or a shared folder) from its cursor and write what changed.

        A page is written before its cursor is saved, so a run cut off part way resumes there. A cursor Dropbox
        reset is dropped and the namespace listed from the start; once that listing has finished, what it no longer
        shows is checked and removed. A page that cannot be read ends this namespace for this run and is recorded,
        so the run is not reported as a success and a full sync removes nothing.
        """
        # _v3: a listing written by an earlier version is read once more from the start, and what it no longer
        # shows is removed, to repair what that version stored (parents lost to a child listed before its
        # folder, paths left by moves, records of replaced files, team folders without their members).
        context = user_id if folder_id is None else f"{user_id}_{folder_id}"
        group = "users" if folder_id is None else "shared_folders"
        sync_point_key = generate_record_sync_point_key(RecordType.DRIVE.value, f"{group}_v3", context)
        if folder_id is None:
            sync_log_name = f"personal folder of member {user_id}"
            record_group_id = user_id
        else:
            sync_log_name = f"shared folder {folder_id} for member {user_id}"
            record_group_id = folder_id
        sync_point = await self.dropbox_cursor_sync_point.read_sync_point(sync_point_key)
        older = sync_point.get('cursor') is None and bool((await self.dropbox_cursor_sync_point.read_sync_point(
            generate_record_sync_point_key(RecordType.DRIVE.value, f"{group}_v2", context))).get('cursor'))
        # A folder with no live record (new, shared again, restored from the archive) is listed in full: an old
        # cursor would list only what changed since, and its records went with the group when it was deleted.
        cursor = None if folder_id in self._fresh_folders else sync_point.get('cursor')
        if cursor is None and sync_point.get('cursor'):
            # Not kept: a run that cannot finish this listing would leave the next one reading only changes since then.
            await self.dropbox_cursor_sync_point.update_sync_point(sync_point_key, sync_point_data={"cursor": None})
        dates = self._get_date_filters()
        parents = ParentResolver(
            stored_id_at=lambda path: self._stored_id_at(path, record_group_id),
            ask_dropbox=lambda path: self._ask_parent_id(path, user_id, folder_id),
        )
        problems_before = len(self._health.problems)
        # A listing from the start (a full sync, a new or restored folder) shows what exists, not what was deleted
        # since the last cursor, which Dropbox reports only once: what it does not show is checked once it ends.
        relisting = older or cursor is None
        listed: set[str] = set()
        held = restart = False
        entries_read = 0
        self.logger.debug(f"Starting sync loop for: {sync_log_name} (cursor: {bool(cursor)})")
        while True:
            try:
                async with self.rate_limiter:
                    if cursor:
                        result = await self.data_source.files_list_folder_continue(
                            cursor, team_member_id=user_id, team_folder_id=folder_id,
                        )
                    else:
                        result = await self.data_source.files_list_folder(
                            path="", team_member_id=user_id, team_folder_id=folder_id, recursive=True,
                            include_has_explicit_shared_members=True,
                        )
            except Exception as e:  # the data source normally answers failures, it does not raise
                result = DropboxResponse(success=False, error=str(e))
            if not result.success:
                if cursor and is_cursor_reset(result.error):
                    self.logger.warning(f"[{sync_log_name}] Dropbox reset the cursor; listing it again from the start")
                    self._health.relisted.append(sync_log_name)
                    relisting, cursor = True, None
                    listed.clear()
                    continue
                if is_auth_error(result.error):
                    self._health.auth_failed(result.error)
                    return
                self.logger.warning(f"[{sync_log_name}] Dropbox API call failed: {error_kind(result.error)}")
                self._health.skipped(f"listing of {sync_log_name}", error_kind(result.error))
                return

            entries = result.data.entries
            entries_read += len(entries)
            self.logger.debug(f"[{sync_log_name}] Got {len(entries)} entries. Has_more: {result.data.has_more}")
            page_problems = len(self._health.problems) + self._health.unclear_answers
            updates = []
            async for _record, _permissions, record_update in self._process_dropbox_items_generator(
                entries, user_id, user_email, record_group_id, folder_id is None,
                modified_after=dates[0], modified_before=dates[1], created_after=dates[2], created_before=dates[3],
                shared_folder_ids=known_shared_folders, parents=parents,
            ):
                updates.append(record_update)
                listed.add(record_update.external_record_id)
            if relisting:
                listed.update(getattr(e, "id", None) for e in entries if not isinstance(e, DeletedMetadata))
            await self._write_updates(updates, sync_log_name)
            # A moved folder whose paths could not all be rewritten: listed again from the start, which writes
            # every path below it. Saved now: replayed from an older cursor, the move would no longer show.
            if not await self._repath_moved_folders():
                restart = True
                await self.dropbox_cursor_sync_point.update_sync_point(sync_point_key, sync_point_data={"cursor": None})

            cursor = result.data.cursor
            # Dropbox lists a change once: after a page with a failed entry the saved cursor stays before it, and
            # the next run reads it again (its writes are idempotent). The pages after it are still written.
            held = held or len(self._health.problems) + self._health.unclear_answers > page_problems
            if not (held or restart):
                await self.dropbox_cursor_sync_point.update_sync_point(sync_point_key, sync_point_data={"cursor": cursor})
            if result.data.has_more is not True:
                break

        if relisting and len(self._health.problems) == problems_before:
            outcome = await remove_unlisted(
                self.data_entities_processor, self.connector_id, record_group_id, listed,
                lambda record: self._team_item_still_exists(record, user_id), self.logger,
            )
            self._note_delete_outcome(outcome)
        self.logger.info(f"Completed sync loop for: {sync_log_name} | entries={entries_read}")

    async def _write_updates(self, updates: List[RecordUpdate], sync_log_name: str) -> set[str]:
        """Write a page's records in the order Dropbox listed them.

        Returns the Dropbox ids of the records that were saved with their members: one the graph's schema refused is
        left out without an error.

        Records whose own members were read (or are known to be none) are written with them, in one batch: a
        moved, renamed or edited record and a folder made in the same change land together, so a child never
        waits for a parent that is not stored yet. A record whose members could not be read keeps its stored
        grants: it is written as a metadata or content update, which leaves them alone.
        """
        batch: list[tuple[FileRecord, list[Permission]]] = []
        saved: set[str] = set()

        async def flush() -> None:
            if batch:
                self.logger.debug(f"[{sync_log_name}] Processing batch of {len(batch)} records.")
                written = await self.data_entities_processor.on_new_records(list(batch))
                saved.update(record.external_record_id for record in written or ())
                batch.clear()

        for update in updates:
            if update.new_permissions is not None or update.is_new:
                batch.append((update.record, list(update.new_permissions or [])))
                if len(batch) >= self.batch_size:
                    await flush()
                continue
            await flush()
            if update.content_changed:
                await self.data_entities_processor.on_record_content_update(update.record)
            else:
                await self.data_entities_processor.on_record_metadata_update(update.record)
        await flush()
        return saved

    async def _handle_record_updates(self, record_update: RecordUpdate) -> bool:
        """Write one re-read record (after a sharing event, or a reindex that found it changed), or delete one.

        True when the record was saved with its members.
        """
        if record_update.is_deleted:
            # The update carries Dropbox's id; records are deleted by their key.
            existing = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, record_update.external_record_id
            )
            if existing:
                await self.data_entities_processor.on_record_deleted(record_id=existing.id)
            return False
        saved = await self._write_updates([record_update], "re-read")
        await self._repath_moved_folders()
        return record_update.external_record_id in saved

    async def _repath_moved_folders(self) -> bool:
        """Rewrite the stored paths below each folder that moved; False when a walk stopped at its cap."""
        complete = True
        moved, self._moved_folders = self._moved_folders, []
        for external_id, old_path, new_path in moved:
            _, done = await repath_descendants(self.data_entities_processor, self.connector_id, external_id,
                                               old_path, new_path, self.logger)
            if not done:
                self._health.skipped(f"paths below {new_path}", "could not all be rewritten; listed again next run")
            complete = complete and done
        return complete

    def get_app_users(self, users: DropboxResponse | List) -> List[AppUser]:
        members = users if isinstance(users, list) else users.data.members
        app_users: List[AppUser] = []
        for member in members:
            profile = member.profile
            app_users.append(
                AppUser(
                    app_name=self.connector_name,
                    connector_id=self.connector_id,
                    source_user_id=profile.team_member_id,
                    full_name=profile.name.display_name,
                    email=profile.email,
                    is_active=(profile.status._tag == "active"),
                    source_role=member.role._tag,
                )
            )
        return app_users

    async def _read_authenticated_admin(self) -> tuple[str | None, str | None]:
        """The email and team member id of the admin who generated the team token, so a creator whose
        PipesHub email differs still resolves that account's permissions. (None, None) when it cannot be read."""
        if not self.data_source:
            return None, None
        profile = None
        try:
            response = await self.data_source.team_token_get_authenticated_admin()
            if response.success:
                profile = getattr(response.data, "admin_profile", None)
            else:
                self.logger.debug("Dropbox did not return the authenticated admin: %s", error_kind(response.error))
                if is_auth_error(response.error):
                    self._health.auth_failed(response.error)
        except Exception as e:
            self.logger.debug("Could not read the authenticated Dropbox admin: %s", type(e).__name__)
            return None, None
        return getattr(profile, "email", None), getattr(profile, "team_member_id", None)

    async def _sync_members(self) -> List[AppUser]:
        """Every member of the team, saved as the connector's users, and the access of those who can no longer
        open anything (suspended, invited, removed) withdrawn. Returns the members."""
        members = await read_team_members(self.data_source)
        self._people_by_account = members.people_by_account()
        self._people_by_member = members.people_by_member()
        # Active, invited and suspended members alike.
        listing = self._user_listing = SourceUserListing(includes_inactive=True)
        if members.auth_error:
            self._health.auth_failed(members.error)
            listing.cut(f"the member list could not be read: {error_kind(members.error)}")
            return []
        admin_member_id = getattr(self, "_authenticated_admin_id", None)
        for member in members.raw:
            listing.add_row(member.profile.email, member.profile.team_member_id)
            # A secondary email of the admin account itself means the creator is that account's owner, not a
            # member with an account of their own: they hold the admin's token and keep its link.
            if admin_member_id and member.profile.team_member_id == admin_member_id:
                continue
            # A creator whose email is one of a member's secondary emails is that member.
            for secondary in getattr(member.profile, "secondary_emails", None) or []:
                if email := getattr(secondary, "email", None):
                    listing.add_row(email, member.profile.team_member_id)
        if members.complete:
            listing.finish()
        else:
            listing.cut(f"the member list was not read to its end: {error_kind(members.error)}")
        if not members.raw:
            raise RuntimeError(f"Could not list the Dropbox team's members: {error_kind(members.error)}")
        self._team_list_complete = members.complete
        self._suspended_ids = {
            m.profile.team_member_id for m in members.raw if m.profile.status._tag == "suspended"
        }
        if not members.complete:
            self._health.skipped("team member list", error_kind(members.error))
        app_users = self.get_app_users(members.raw)
        self._team_emails = {u.email.lower() for u in app_users if u.email}
        # Only an active member is linked. An invited one "has not joined the team yet" and a suspended one "is no
        # longer a member of the team" (TeamMemberStatus, https://github.com/dropbox/dropbox-api-spec team.stone);
        # linked, one sharing an active member's address reads as that address changing hands. Withdrawn below,
        # and linked again once Dropbox lists it active.
        active = [u for u in app_users if u.is_active]
        if active:
            await self.data_entities_processor.on_new_app_users(active)
        if members.complete:
            stored = await self.data_entities_processor.get_all_app_users(self.connector_id, raise_on_error=True)
            gone = withdrawn(stored, members)
            if gone:
                self.logger.info(f"Withdrawing Dropbox access from {len(gone)} member(s) who are not active")
                await self.data_entities_processor.withdraw_app_user_access(self.connector_id, gone)
            # A member no longer on the team at all has no Dropbox home to read; a suspended one keeps theirs,
            # since what they shared stays shared (Dropbox Help: "sharing relationships remain intact").
            listed = {m.profile.team_member_id for m in members.raw}
            for user in gone:
                if user.source_user_id not in listed:
                    self.logger.debug(f"Member {user.source_user_id} left the team; removing their Dropbox home")
                    await self.data_entities_processor.on_record_group_deleted(
                        external_group_id=user.source_user_id, connector_id=self.connector_id,
                        trash_live_records=True,
                    )
        else:
            # A partial list still withdraws the members its pages reported invited or suspended.
            await self.data_entities_processor.withdraw_reported_unusable(
                self.connector_id, {u.source_user_id for u in app_users if not u.is_active})
        return app_users

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A run that skipped part of Dropbox did not see everything, so a full sync must remove nothing. Files still
        to be read again do not count: they are kept as stored (``_owe_file``), or stay in the trash."""
        return FullSyncCoverage(complete=self._health.source_read)

    async def run_sync(self) -> None:
        """Runs a sync from the Dropbox account root: each folder from its cursor, or in full after a full-sync request.

        A run that could not read part of Dropbox, or whose credentials Dropbox refused, raises at the end: it is
        recorded as failed, a full sync removes nothing, and the people who own the connector are told once.
        """
        self._health = SyncHealth()
        self._external_emails = set()
        self._activity_log_missing: str | None = None
        # Found again each run from what is stored: a folder is listed from the start only in the run that finds
        # it fresh, and a move a stopped run did not finish is listed again, its cursor not having passed it.
        self._fresh_folders = set()
        self._moved_folders = []
        self._kept_folders = set()
        try:
            await self._sync_steps()
        except Exception as ex:
            if is_auth_error(ex):
                self._health.auth_failed(ex)
            else:
                self._health.skipped("the sync", error_kind(ex))
            raise
        finally:
            self.last_sync_summary = {
                "skipped": len(self._health.problems) + len(self._health.owed_files) + len(self._health.unchecked),
                "relisted": len(self._health.relisted),
            }
            await SyncNotices(self).report(self._health, activity_log_missing=self._activity_log_missing)
        self._health.raise_if_incomplete()

    async def _sync_steps(self) -> None:
        activity_log_missing: str | None = None
        self.logger.info("Starting Dropbox full sync.")

        # Reset so a listing left by an earlier run never counts.
        self._user_listing = None
        self._team_emails = set()
        await self.drop_authenticator_link_if_listed()
        admin_email, admin_id = await self._read_authenticated_admin()
        self._authenticated_admin_id = admin_id
        if self._health.auth_error is not None:
            return

        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service, "dropbox", self.connector_id, self.logger
        )

        # Step 1: every member, every run: who is on the team and who may still read is read again each time.
        self.logger.info("Syncing users...")
        app_users = await self._sync_members()
        if self._health.auth_error is not None:
            return
        await self.register_authenticated_source_user(admin_email, admin_id, listing=self._user_listing)

        # Step 2: fetch and sync all user groups
        group_sync_key = generate_record_sync_point_key("user_group_events", "team_events", "global")
        group_sync_point = await self.dropbox_cursor_sync_point.read_sync_point(group_sync_key)

        if not group_sync_point.get('cursor'):
            # Unlicensed, no group is read and no cursor taken: one taken now would leave the first licensed run
            # reading changes only, and the groups that already exist would never be stored.
            if not await self._copies_no_source_access():
                self.logger.info("Running a FULL sync for user groups...")
                # The cursor is taken before the groups are read, so a change made while they are read is
                # listed by the next run.
                activity_log_missing = await self._initialize_event_cursor(group_sync_key, EventCategory.groups)
                await self._sync_user_groups()
        else:
            self.logger.info("Running an INCREMENTAL sync for user groups...")
            await self._sync_group_changes_with_cursor()

        # Step 3: team folder events (renames, archives, deletes).
        record_group_sync_key = generate_record_sync_point_key("record_group_events", "team_events", "global")
        record_group_sync_point = await self.dropbox_cursor_sync_point.read_sync_point(record_group_sync_key)
        if not record_group_sync_point.get('cursor'):
            await self._initialize_event_cursor(record_group_sync_key, EventCategory.team_folders)
        else:
            await self._sync_record_group_changes_with_cursor(app_users)

        await self.sync_personal_record_groups(app_users)

        # Deletes earlier runs could not confirm.
        owed = await self._owed.load()
        try:
            if owed:
                self._owed.settle(await recheck_owed_deletes(
                    self.data_entities_processor, self.connector_id, owed,
                    lambda record: self._team_item_still_exists(record, None), self.logger,
                ))

            # Step 4: fetch and sync all user drives (shared and team folders are record groups, written first).
            self.logger.info("Syncing User Drives")
            await self._process_users_in_batches(app_users)
            if self._health.auth_error is not None:
                return

            # Step 4.5 sync for permissions changes
            sharing_sync_key = generate_record_sync_point_key("sharing_events", "team_events", "global")
            sharing_sync_point = await self.dropbox_cursor_sync_point.read_sync_point(sharing_sync_key)

            if not sharing_sync_point.get('cursor'):
                self.logger.debug("Initializing cursor for sharing events...")
                activity_log_missing = await self._initialize_event_cursor(sharing_sync_key, EventCategory.sharing) \
                    or activity_log_missing
                # A full sync starts without a cursor; the files still to be read again are kept through it.
                if not await self._copies_no_source_access():
                    await (await self._retry_owed_file_member_reads()).save()
            else:
                self.logger.info("Running an INCREMENTAL sync for sharing events...")
                await self._sync_sharing_changes_with_cursor(sharing_sync_key, sharing_sync_point.get('cursor'))

            # People outside the team that something is shared with reach the app only through this membership.
            if self._external_emails:
                await self.data_entities_processor.on_external_app_users(sorted(self._external_emails), self.connector_id)
            # Judged by the stored grants, which a file still to be read again keeps.
            if self._health.source_read:
                await self.data_entities_processor.reap_external_app_users(self.connector_id)
        finally:
            # Deletes owed so far are kept even when this run stops part way.
            await self._owed.save()
        self._activity_log_missing = activity_log_missing

        self.logger.info("Dropbox full sync completed.")

    async def _initialize_event_cursor(self, sync_key: str, category: EventCategory,
                                       start_time: datetime | None = None,
                                       pending: dict[str, list[str]] | None = None) -> str | None:
        """
        Take a cursor of the team's activity log from now (or from ``start_time``) on.

        A write replaces the stored document, so the work still owed beside the cursor (its ``pending*`` lists)
        is written with the new cursor: ``pending`` when given, else what is stored.

        Returns Dropbox's error when the log cannot be read (a plan without it, or no events.read), else None.
        """
        try:
            from dropbox.team_common import TimeRange

            current_time = start_time or datetime.now(timezone.utc)
            # TimeRange with only start_time means "from then onwards"
            response = await self.data_source.team_log_get_events(
                category=category,
                time=TimeRange(start_time=current_time),
                limit=1
            )

            if response.success and hasattr(response.data, 'cursor') and response.data.cursor:
                if pending is None:
                    stored = await self.dropbox_cursor_sync_point.read_sync_point(sync_key) or {}
                    pending = {key: value for key, value in stored.items() if key.startswith("pending")}
                await self.dropbox_cursor_sync_point.update_sync_point(
                    sync_key, {"cursor": response.data.cursor, **pending}
                )
                self.logger.debug(f"✓ Initialized cursor for {category} from {current_time}")
                return None
            error = response.error if not response.success else 'No cursor returned'
            self.logger.warning(f"Could not initialize cursor for {category}: {error_kind(error)}")
            if is_auth_error(error) and not missing_scope(error):
                self._health.auth_failed(error)
            return error_kind(error)
        except Exception as e:
            log_unexpected(self.logger, f"Could not initialize event cursor for {category}: {type(e).__name__}", e)
            return error_kind(e)

    async def _fetch_group_members(self, group_id: str, group_name: str, *, raise_on_partial: bool = False) -> list:
        """
        Fetch all members for a group with pagination.
        Extracted from _sync_user_groups section 3a for reusability.

        With raise_on_partial, a later page that can't be read raises instead of
        ending the list early, for a caller that saves the list in place of the stored one.
        """
        all_members = []

        members_response = await self.data_source.team_groups_members_list(group=group_id)
        if not members_response.success:
            raise Exception(f"Error fetching members for group {group_name}: {error_kind(members_response.error)}")

        all_members.extend(members_response.data.members)
        member_cursor = members_response.data.cursor
        member_has_more = members_response.data.has_more

        while member_has_more:
            self.logger.debug(f"Fetching more members for {group_name}...")
            members_response = await self.data_source.team_groups_members_list_continue(member_cursor)

            if not members_response.success:
                if raise_on_partial:
                    raise Exception(f"Error fetching more members for group {group_name}: {error_kind(members_response.error)}")
                self.logger.warning(f"Error during member pagination for {group_name}: {error_kind(members_response.error)}")
                break

            all_members.extend(members_response.data.members)
            member_cursor = members_response.data.cursor
            member_has_more = members_response.data.has_more

        return all_members

    def _extract_folder_info_from_event(self, event) -> tuple[Optional[str], Optional[str]]:
        """
        Extract folder ID and name from event assets.

        Returns:
            Tuple of (folder_id, folder_name) or (None, None) if extraction fails
        """
        folder_id = None
        folder_name = None

        for asset in event.assets:
            if asset.is_folder():
                folder_info = asset.get_folder()
                folder_name = folder_info.display_name

                if (folder_info.path and
                    folder_info.path.namespace_relative and
                    folder_info.path.namespace_relative.ns_id):
                    folder_id = folder_info.path.namespace_relative.ns_id
                break

        return folder_id, folder_name

    async def _create_and_sync_single_record_group(
        self,
        folder_id: str,
        folder_name: str,
        team_admin_user
    ) -> None:
        """
        Fetch folder members and create a single record group.
        Used by both full sync and incremental event handling.

        Args:
            folder_id: The Dropbox team folder ID (ns_id)
            folder_name: The display name of the folder
            team_admin_user: AppUser with team_admin role for API calls
        """
        try:
            # Fetch folder members with pagination
            all_users_list = []
            all_groups_list = []

            folder_members = await self.data_source.sharing_list_folder_members(
                shared_folder_id=folder_id,
                team_member_id=team_admin_user.source_user_id,
                as_admin=True
            )

            if not folder_members.success:
                self.logger.warning(
                    f"Failed to fetch members for folder '{folder_name}': {error_kind(folder_members.error)}"
                )
                return

            # Collect members from first page
            if folder_members.data.users:
                all_users_list.extend(folder_members.data.users)
            if folder_members.data.groups:
                all_groups_list.extend(folder_members.data.groups)

            # Handle pagination
            cursor = folder_members.data.cursor
            has_more = getattr(folder_members.data, 'has_more', False)

            while has_more:
                self.logger.debug(f"Fetching more members for folder '{folder_name}'...")

                members_continue = await self.data_source.sharing_list_folder_members_continue(
                    cursor=cursor,
                    team_member_id=team_admin_user.source_user_id,
                    as_admin=True
                )

                if not members_continue.success:
                    self.logger.warning(
                        f"Error during member pagination for folder '{folder_name}': {error_kind(members_continue.error)}"
                    )
                    break

                if members_continue.data.users:
                    all_users_list.extend(members_continue.data.users)
                if members_continue.data.groups:
                    all_groups_list.extend(members_continue.data.groups)

                cursor = members_continue.data.cursor
                has_more = getattr(members_continue.data, 'has_more', False)

            self.logger.debug(
                f"Fetched {len(all_users_list)} users and {len(all_groups_list)} groups "
                f"for folder '{folder_name}'"
            )

            # Create record group
            record_group = RecordGroup(
                name=folder_name,
                org_id=self.data_entities_processor.org_id,
                external_group_id=folder_id,
                description="Team Folder",
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                group_type=RecordGroupType.DRIVE,
            )

            # Create permissions
            dropbox_to_permission_type = {
                'owner': PermissionType.OWNER,
                'editor': PermissionType.WRITE,
                'viewer': PermissionType.READ,
            }

            permissions_list = []
            await self._check_outside_members(all_users_list, f"team folder {folder_id}")

            for user_info in all_users_list:
                access_level_tag = user_info.access_type._tag
                permission_type = dropbox_to_permission_type.get(access_level_tag, PermissionType.READ)

                user_permission = Permission(
                    email=user_info.user.email,
                    external_id=member_grant_id(user_info.user),
                    type=permission_type,
                    entity_type=EntityType.USER
                )
                permissions_list.append(user_permission)

            for group_info in all_groups_list:
                access_level_tag = group_info.access_type._tag
                permission_type = dropbox_to_permission_type.get(access_level_tag, PermissionType.READ)

                group_permission = Permission(
                    external_id=group_info.group.group_id,
                    type=permission_type,
                    entity_type=EntityType.GROUP
                )
                permissions_list.append(group_permission)

            # Submit to processor
            await self.data_entities_processor.on_new_record_groups([(record_group, permissions_list)])
            self.logger.debug(f"Successfully synced record group '{folder_name}' ({folder_id})")

        except Exception as e:
            log_unexpected(self.logger, f"Error creating record group for folder '{folder_name}' ({folder_id}): {type(e).__name__}", e)
            raise


    async def sync_personal_record_groups(self, users: List[AppUser]) -> None:
        record_groups = []
        for user in users:
            # Validate data first
            if not user.full_name or not user.full_name.strip():
                self.logger.warning(f"⚠️ Skipping member {user.source_user_id} with an empty full_name")
                continue

            if not user.source_user_id or not user.source_user_id.strip():
                self.logger.warning("⚠️ Skipping a member with an empty source_user_id")
                continue

            record_group = RecordGroup(
                name=user.full_name,
                org_id=self.data_entities_processor.org_id,
                description="Personal Folder",
                external_group_id=user.source_user_id,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                group_type=RecordGroupType.DRIVE,
            )

            # Create permission for the user (OWNER)
            user_permission = Permission(
                external_id=user.source_user_id,     # the account the address is linked to: holds a re-used address
                email=user.email,
                type=PermissionType.OWNER,
                entity_type=EntityType.USER
            )

            # Append the record group and its associated permissions
            record_groups.append((record_group, [user_permission]))

        await self.data_entities_processor.on_new_record_groups(record_groups)

    async def _sync_record_group_changes_with_cursor(self, users: List[AppUser]) -> None:
        """
        Syncs record group (team folder) changes incrementally using the team event log cursor.
        """
        try:
            self.logger.info("Starting incremental sync for record groups...")

            sync_point_key = generate_record_sync_point_key(
                "record_group_events", "team_events", "global"
            )

            sync_point = await self.dropbox_cursor_sync_point.read_sync_point(sync_point_key)
            cursor = sync_point.get('cursor')

            if not cursor:
                self.logger.warning("No cursor found for incremental record group sync.")
                # Initialize cursor for team folder events
                await self._initialize_event_cursor(sync_point_key, EventCategory.team_folders)
                return

            has_more = True
            latest_cursor_to_save = cursor
            events_read = 0

            while has_more:
                try:
                    async with self.rate_limiter:
                        response = await self.data_source.team_log_get_events_continue(cursor)

                    if not response.success:
                        self.logger.warning(f"Error fetching team folder event log: {error_kind(response.error)}")
                        if is_cursor_reset(response.error):
                            await self._initialize_event_cursor(sync_point_key, EventCategory.team_folders)
                            self.logger.info("Read the team folder changes", extra={"events": events_read, "cursor_reset": True})
                            return
                        self._health.skipped("team folder changes", error_kind(response.error))
                        break

                    events = response.data.events
                    self.logger.debug(f"Processing {len(events)} team folder events.")
                    events_read += len(events)

                    for event in events:
                        try:
                            await self._process_record_group_event(event, users)
                        except Exception as e:
                            log_unexpected(self.logger, f"Error processing record group event: {type(e).__name__}", e)
                            continue

                    latest_cursor_to_save = response.data.cursor
                    has_more = response.data.has_more
                    cursor = latest_cursor_to_save

                except Exception as e:
                    log_unexpected(self.logger, f"Error in record group sync loop: {type(e).__name__}", e)
                    has_more = False

            self.logger.info("Read the team folder changes", extra={"events": events_read})
            if latest_cursor_to_save:
                await self.dropbox_cursor_sync_point.update_sync_point(
                    sync_point_key,
                    sync_point_data={"cursor": latest_cursor_to_save}
                )

        except Exception as e:
            log_unexpected(self.logger, f"Fatal error in incremental record group sync: {type(e).__name__}", e)
            raise

    async def _process_record_group_event(self, event, users) -> None:
        """
        Process a single record group (team folder) event from the Dropbox audit log.
        """
        try:
            event_type = event.event_type._tag
            # Not the whole event: its actor and participants carry members' emails and names.
            self.logger.debug(f"Processing record group event: {event_type}")

            if event_type == "team_folder_create":
                await self._handle_record_group_created_event(event, users)
            elif event_type == "team_folder_rename":
                await self._handle_record_group_renamed_event(event)
            elif event_type == "team_folder_permanently_delete":
                await self._handle_record_group_deleted_event(event)
            elif event_type == "team_folder_change_status":
                await self._handle_record_group_status_changed_event(event, users)
            else:
                self.logger.debug(f"Ignoring event type: {event_type}")

        except Exception as e:
            log_unexpected(self.logger, f"Error processing record group event of type {getattr(event, 'event_type', 'unknown')}: {type(e).__name__}", e)

    async def _handle_record_group_created_event(self, event, users: List[AppUser]) -> None:
        """Handle team_folder_create events."""
        folder_id, folder_name = self._extract_folder_info_from_event(event)

        if not folder_id or not folder_name:
            self.logger.warning(
                f"Could not extract folder info from team_folder_create event. "
                f"folder_id={folder_id}, folder_name={folder_name}"
            )
            return

        self.logger.debug(f"Creating record group for team folder '{folder_name}' (ID: {folder_id})")

        # Find team admin user
        team_admin_user = None
        for user in users:
            if user.source_role == "team_admin":
                team_admin_user = user
                break

        if not team_admin_user:
            self.logger.warning("No team admin user found. Cannot sync newly created folder.")
            return

        try:
            await self._create_and_sync_single_record_group(folder_id, folder_name, team_admin_user)
            self.logger.debug(f"Successfully processed team_folder_create event for '{folder_name}'")
        except Exception as e:
            log_unexpected(self.logger, f"Error processing team_folder_create event for folder '{folder_name}' ({folder_id}): {type(e).__name__}", e)

    async def _handle_record_group_renamed_event(self, event) -> None:
        """Handle team_folder_rename events."""
        folder_id, new_name = self._extract_folder_info_from_event(event)

        # Try to get old name from event details
        old_name = None
        if hasattr(event.details, 'get_team_folder_rename_details'):
            rename_details = event.details.get_team_folder_rename_details()
            old_name = getattr(rename_details, 'previous_folder_name', None)

        if not folder_id or not new_name:
            self.logger.warning(
                f"Could not extract required info from team_folder_rename event. "
                f"folder_id={folder_id}, new_name={new_name}"
            )
            return

        self.logger.debug(f"Renaming record group {folder_id} from '{old_name}' to '{new_name}'")

        try:
            await self.data_entities_processor.update_record_group_name(folder_id, new_name, old_name, self.connector_id)
        except Exception as e:
            log_unexpected(self.logger, f"Error processing team_folder_rename event for folder {folder_id}: {type(e).__name__}", e)

    async def _handle_record_group_deleted_event(self, event) -> None:
        """Handle team_folder_permanently_delete events."""
        folder_id, folder_name = self._extract_folder_info_from_event(event)

        if not folder_id:
            self.logger.warning("Could not extract folder_id from team_folder_permanently_delete event")
            return

        self.logger.debug(f"Deleting record group '{folder_name}' ({folder_id})")

        try:
            # Team folder events run before the drive sync reaches the folder's files.
            await self.data_entities_processor.on_record_group_deleted(
                external_group_id=folder_id,
                connector_id=self.connector_id,
                trash_live_records=True,
            )
        except Exception as e:
            log_unexpected(self.logger, f"Error processing team_folder_permanently_delete event for folder {folder_id}: {type(e).__name__}", e)

    async def _handle_record_group_status_changed_event(self, event, users: List[AppUser]) -> None:
        """Handle team_folder_change_status events."""

        folder_id, folder_name = self._extract_folder_info_from_event(event)

        # Extract old and new status from event details
        old_status = None
        new_status = None

        if hasattr(event.details, 'get_team_folder_change_status_details'):
            status_details = event.details.get_team_folder_change_status_details()
            old_status = getattr(status_details.previous_value, '_tag', None)
            new_status = getattr(status_details.new_value, '_tag', None)

        if not folder_id or not new_status:
            self.logger.warning(
                f"Could not extract required info from team_folder_change_status event. "
                f"folder_id={folder_id}, old_status={old_status}, new_status={new_status}"
            )
            return

        self.logger.debug(
            f"Status change for record group '{folder_name}' ({folder_id}): "
            f"{old_status} -> {new_status}"
        )

        try:
            # If changing TO active from any other status, treat as creation/reactivation
            if new_status == 'active':
                self.logger.debug(
                    f"Folder '{folder_name}' is now active. Syncing as new/reactivated record group."
                )

                await self._handle_record_group_created_event(event, users)

            # If changing FROM active to any other status (archived, etc.), treat as deletion
            elif old_status == 'active':
                self.logger.debug(
                    f"Folder '{folder_name}' is no longer active. Deleting record group."
                )
                await self._handle_record_group_deleted_event(event)

            # For other status transitions (e.g., archived -> permanently_deleted), log but don't act
            else:
                self.logger.debug(
                    f"Status change from {old_status} to {new_status} for '{folder_name}'. "
                    f"No action needed (folder was already inactive)."
                )

        except Exception as e:
            log_unexpected(self.logger, f"Error processing team_folder_change_status event for folder {folder_id}: {type(e).__name__}", e)

    async def run_incremental_sync(self) -> None:
        """Every run is incremental already: each folder is listed from its cursor."""
        await self.run_sync()

    async def get_signed_url(self, record: Record) -> Optional[str]:
        if not self.data_source:
            raise connector_not_ready(self.display_name)
        try:
            file_record = await self.data_entities_processor.get_file_record_by_id(record.id)
            if not file_record:
                self.logger.warning(f"No file record found for node: {record.id}")
                raise not_downloadable(
                    "This item is missing the file metadata needed to download it.",
                    connector=self.display_name,
                )
            members = await self._members_with_access(record, _MAX_STREAM_CANDIDATES)
            if not members:
                self.logger.warning(f"No user found with permission to node: {record.id}")
                raise not_downloadable(
                    "PipesHub has no user with access to this item, so it cannot be "
                    "downloaded.",
                    connector=self.display_name,
                )
            # A path in a shared namespace is relative to that namespace's root.
            team_folder_id = None
            if record.external_record_group_id and not record.external_record_group_id.startswith("dbmid:"):
                team_folder_id = record.external_record_group_id

            last_error: ApiError | None = None
            for team_member_id in members:
                try:
                    response = await self.data_source.files_get_temporary_link(
                        path=file_record.path,
                        team_folder_id=team_folder_id,
                        team_member_id=team_member_id,
                        raise_on_error=True,
                    )
                except ApiError as e:
                    # That member cannot open it (moved out of their view, access removed): ask the next.
                    self.logger.debug(f"Member {team_member_id} could not open record {record.id}: {type(e).__name__}")
                    last_error = e
                    continue
                raise_for_stream_fetch(
                    success=response.success,
                    has_payload=bool(response.data),
                    connector=self.display_name,
                    message=response.error,
                )
                return response.data.link
            raise last_error
        except HTTPException:
            raise
        except Exception as e:
            log_unexpected(self.logger, f"Error creating signed URL for record {record.id}: {type(e).__name__}", e)
            raise to_stream_error(e, connector=self.display_name) from e


    async def stream_record(self, record: Record) -> StreamingResponse:
        signed_url = await self.get_signed_url(record)
        if not signed_url:
            raise not_found_at_source(self.display_name)

        return create_stream_record_response(
            stream_content(
                signed_url,
                record_id=record.id,
                file_name=record.record_name,
                connector=self.display_name,
                public_only=public_only_for_scope(self.scope),
            ),
            filename=record.record_name,
            mime_type=record.mime_type,
            fallback_filename=f"record_{record.id}"
        )

    async def test_connection_and_access(self) -> bool:
        """Whether Dropbox accepts the team token. users/get_current_account is not a team route (a team token
        needs a member to act as), so the admin the token was linked by is asked for instead."""
        if not self.data_source:
            return False
        try:
            response = await self.data_source.team_token_get_authenticated_admin()
        except Exception as e:
            if is_source_outage(e):
                raise
            log_unexpected(self.logger, f"Dropbox connection test failed: {type(e).__name__}", e)
            return False
        if not response.success:
            self.logger.error(f"Dropbox connection test failed: {error_kind(response.error)}")
            return False
        self.logger.info("Dropbox connection test successful.")
        return True

    def handle_webhook_notification(self, notification: Dict) -> None:
        """Handles a webhook notification by triggering an incremental sync."""
        self.logger.info("Dropbox webhook received. Triggering incremental sync.")
        self.request_sync()

    async def cleanup(self) -> None:
        self.logger.info("Cleaning up Dropbox connector resources.")
        self.data_source = None

    async def reindex_records(self, records: List[Record]) -> None:
        """
        Reindex records from Dropbox.

        This method checks each record at the source for updates:
        - If the record has changed (metadata, content, or permissions), it updates the DB
        - If the record hasn't changed, it publishes a reindex event for the existing record
        """
        try:
            if not records:
                self.logger.debug("No records to reindex")
                return

            self.logger.debug(f"Starting reindex for {len(records)} Dropbox records")

            # Ensure Dropbox client is initialized
            if not self.data_source:
                self.logger.error("Dropbox client not initialized. Call init() first.")
                raise Exception("Dropbox client not initialized. Call init() first.")

            def is_external(email: str) -> bool:
                # A connector that has not listed the team since it started cannot tell outsiders apart.
                return bool(self._team_emails) and email.lower() not in self._team_emails

            # A grant saved here brings its membership with it, as a sync gives it: without it a first share made by a
            # reindex is unreachable until the next sync, and a sync's reaper may drop the membership it already had.
            with members_with_grants(is_external):
                # Check records at source for updates
                org_id = self.data_entities_processor.org_id
                updated: list[RecordUpdate] = []
                non_updated_records = []

                for record in records:
                    try:
                        update = await self._check_and_fetch_updated_record(org_id, record)
                        if update is not None:
                            updated.append(update)
                        if update is None or not update.content_changed:
                            # Unchanged content raises no index event when written, so it is re-indexed here.
                            non_updated_records.append(record)
                    except ReindexSuperseded:
                        raise
                    except Exception as e:
                        log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {type(e).__name__}")
                        continue

                # Write records that changed at source; their content events re-index them.
                if updated:
                    await self._write_updates(updated, "reindex")
                    # A folder that moved is stored at its new path now, so no later listing sees the move: the
                    # paths below it are rewritten here.
                    await self._repath_moved_folders()
                    self.logger.debug(f"Updated {len(updated)} records in DB that changed at source")

            # Publish reindex events for non-updated records
            if non_updated_records:
                await self.data_entities_processor.reindex_existing_records(non_updated_records)
                self.logger.debug(f"Published reindex events for {len(non_updated_records)} non-updated records")

        except Exception as e:
            log_unexpected(self.logger, f"Error during Dropbox reindex: {type(e).__name__}", e)
            raise

    async def _check_and_fetch_updated_record(
        self, org_id: str, record: Record
    ) -> RecordUpdate | None:
        """
        Fetch record from Dropbox and return data for reindexing if changed.

        Args:
            org_id: The organization ID
            record: The record to check for updates

        Returns:
            The update to write if the record has changed, None otherwise
        """
        try:
            external_id = record.external_record_id
            record_group_id = record.external_record_group_id

            if not external_id:
                self.logger.warning(f"Missing external_record_id for record {record.id}")
                return None

            # Get file record for additional info (path, etc.)
            file_record = await self.data_entities_processor.get_file_record_by_id(record.id)

            if not file_record:
                self.logger.warning(f"No file record found for record {record.id}")
                return None

            # Determine if this is a personal folder
            is_person_folder = record_group_id and record_group_id.startswith("dbmid:")

            # Determine team_folder_id for API call
            team_folder_id = None
            if record_group_id and not record_group_id.startswith("dbmid:"):
                team_folder_id = record_group_id

            # Read it as the first member who can still open it (by id, which survives moves).
            metadata_result, team_member_id = None, None
            for candidate in await self._members_with_access(record, _MAX_STREAM_CANDIDATES):
                metadata_result = await self.data_source.files_get_metadata(
                    path=external_id,
                    # Without a licence key no member is read, and this flag still tells whether the file is shared.
                    include_has_explicit_shared_members=True,
                    team_member_id=candidate,
                    team_folder_id=team_folder_id
                )
                if metadata_result and metadata_result.success:
                    team_member_id = candidate
                    break

            if team_member_id is None:
                self.logger.warning(
                    f"No member could read record {record.id}: "
                    f"{error_kind(metadata_result.error) if metadata_result else 'no member with access'}"
                )
                return None
            user_email = ""

            entry = metadata_result.data

            # Check if deleted
            if isinstance(entry, DeletedMetadata):
                self.logger.debug(f"Record {record.id} has been deleted at source")
                return None

            # Written even when name, revision and place are unchanged: its members may have changed alone.
            record_update = await self._process_dropbox_entry(
                entry=entry,
                user_id=team_member_id,
                user_email=user_email,
                record_group_id=record_group_id,
                is_person_folder=is_person_folder,
                force_members=True,
            )
            if not record_update or not record_update.record:
                return None
            self.logger.debug(f"Record {external_id} has changed at source. Updating.")
            record_update.record.id = record.id
            return record_update

        except ReindexSuperseded:
            raise
        except Exception as e:
            log_unexpected(self.logger, f"Error checking Dropbox record {record.id} at source: {type(e).__name__}", e)
            return None

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> NoReturn:
        """Dropbox connector does not support dynamic filter options."""
        raise NotImplementedError("Dropbox connector does not support dynamic filter options")

    @classmethod
    async def create_connector(
        cls,
        logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        data_entities_processor,
        **kwargs,
    ) -> "BaseConnector":
        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )
