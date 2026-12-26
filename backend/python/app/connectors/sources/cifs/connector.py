"""SMB1/CIFS connector for servers that cannot negotiate SMB 2.

pysmb is forced to SMB1. A session that still comes up as SMB2 is rejected;
use the SMB connector for those servers. SMB1 is obsolete wherever SMB 2 is
available.

Permissions are APP_LEVEL. inherit_permissions is set on records so a later
RECORD_LEVEL ACL pass can attach without a graph rewrite.

Limits: one share per instance; NetBIOS name must match on port 139;
directory reparse points are not walked; file id 0/None disables rename
detection; pysmb SUPPORT_SMB2 is process-global and this client sets it false
at import.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import Connectors, PermissionModel
from app.connectors.core.address_policy import public_only_for_scope
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    replace_action_item,
)
from app.connectors.core.base.error.stream_errors import is_source_outage
from app.connectors.core.base.sync_point.sync_point import (
    SyncDataPointType,
    SyncPoint,
)
from app.connectors.core.constants import ConfigPaths, IconPaths
from app.connectors.core.registry.auth_builder import AuthBuilder, AuthType
from app.connectors.core.registry.connector_builder import (
    AuthField,
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterOptionsResponse,
    load_connector_filters,
)
from app.connectors.core.registry.folder_filter_action_item import (
    FOLDER_FILTER_UNMATCHED_CODE,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.cifs.common.apps import CifsApp
from app.connectors.sources.network_share.entities_processor import (
    NetworkShareEntitiesProcessor,
)
from app.connectors.sources.network_share.errors import (
    DialectError,
    DirectoryListingError,
    NetworkShareAuthError,
    ShareListingError,
    ShareWalkIncompleteError,
)
from app.connectors.sources.network_share.operations import (
    create_share_groups,
    reindex_records,
    requeue_parked_records,
    stream_file,
    walk_shares,
)
from app.connectors.sources.network_share.permissions import share_permissions
from app.connectors.sources.network_share.record_mapper import RecordMapper
from app.models.entities import AppUser, Record, User
from app.services.notification.types import NotificationSeverity, NotificationType
from app.sources.client.cifs.cifs import CifsClient
from app.sources.external.cifs.cifs import CifsDataSource
from app.utils.encryption.encryption_service import SecretUnavailable

if TYPE_CHECKING:
    from logging import Logger

    from fastapi.responses import StreamingResponse

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.data_store import DataStoreProvider
    from app.connectors.sources.network_share.protocol import INetworkShareDataSource


@ConnectorBuilder("CIFS")\
    .in_group("CIFS")\
    .with_description(
        "Sync files from SMB1/CIFS shares that cannot negotiate SMB 2. "
        "SMB1 is obsolete on any server that can speak SMB 2; use the SMB connector there."
    )\
    .with_categories(["Storage"])\
    .with_scopes([ConnectorScope.PERSONAL.value, ConnectorScope.TEAM.value])\
    .with_permission_model(PermissionModel.APP_LEVEL)\
    .with_auth([
        AuthBuilder.type(AuthType.BASIC_AUTH).fields([
            AuthField(
                name="server",
                display_name="Server",
                placeholder="192.168.1.10",
                description="Hostname or IP of the CIFS server",
                field_type="TEXT",
                max_length=500,
            ),
            AuthField(
                name="serverName",
                display_name="NetBIOS name",
                placeholder="FILESERVER",
                description="Server NetBIOS name. Must match the server or the session is rejected.",
                field_type="TEXT",
                max_length=15,
                required=False,
                min_length=0,
            ),
            AuthField(
                name="port",
                display_name="Port",
                placeholder="445",
                description="445 uses direct TCP. 139 uses NetBIOS.",
                field_type="NUMBER",
                default_value="445",
            ),
            AuthField(
                name="domain",
                display_name="Domain",
                placeholder="WORKGROUP",
                description="Optional workgroup / domain",
                field_type="TEXT",
                max_length=200,
                required=False,
                min_length=0,
            ),
            AuthField(
                name="username",
                display_name="Username",
                placeholder="Enter username",
                description="Account with at least read access to the share",
                field_type="TEXT",
                max_length=200,
            ),
            AuthField(
                name="password",
                display_name="Password",
                placeholder="Enter password",
                description="Password for the CIFS account",
                field_type="PASSWORD",
                max_length=500,
                is_secret=True,
            ),
            AuthField(
                name="share",
                display_name="Share",
                placeholder="public",
                description="Share to sync. One connector instance syncs one share.",
                field_type="TEXT",
                max_length=200,
            ),
            AuthField(
                name="ntlmVersion",
                display_name="NTLM version",
                placeholder="v2",
                description="Use v1 only for servers that reject NTLMv2. Default v2.",
                field_type="SELECT",
                default_value="v2",
                options=["v2", "v1"],
                required=False,
                min_length=0,
            ),
        ])
    ])\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.CIFS.value))
        .add_documentation_link(DocumentationLink(
            "CIFS / SMB1",
            "https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-cifs/d416ff7c-c536-406e-aef9-13ca3d2d2ae0",
            "setup",
        ))
        .add_documentation_link(DocumentationLink(
            "PipesHub Documentation",
            "https://docs.pipeshub.com/connectors/cifs/cifs",
            "pipeshub",
        ))
        .add_filter_field(CommonFields.folder_paths_filter("share", path_style="windows", wildcards=True))
        .add_filter_field(CommonFields.file_extension_filter())
        .add_filter_field(CommonFields.modified_date_filter("Filter files by modification date."))
        .add_filter_field(CommonFields.created_date_filter("Filter files by creation date. Uses last-write time when the server omits created time."))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(True)
    )\
    .build_decorator()
class CifsConnector(BaseConnector):
    REQUEUE_PARKED = True
    # ConnectorFactory builds this connector's processor from this class.
    processor_cls: type[NetworkShareEntitiesProcessor] = NetworkShareEntitiesProcessor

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
            app=CifsApp(connector_id),
            logger=logger,
            data_entities_processor=data_entities_processor,
            data_store_provider=data_store_provider,
            config_service=config_service,
            connector_id=connector_id,
            scope=scope,
            created_by=created_by,
        )
        self.connector_name = Connectors.CIFS
        self.filter_key = "cifs"
        self.data_source: INetworkShareDataSource | None = None
        self.configured_share: str | None = None
        self.batch_size = 100
        self.mapper = RecordMapper()
        self.sync_filters = FilterCollection()
        self.indexing_filters = FilterCollection()
        self.record_sync_point = SyncPoint(
            connector_id=self.connector_id,
            org_id=self.data_entities_processor.org_id,
            sync_data_point_type=SyncDataPointType.RECORDS,
            data_store_provider=self.data_store_provider,
        )

    def get_app_users(self, users: list[User]) -> list[AppUser]:
        return [
            AppUser(
                app_name=self.connector_name,
                connector_id=self.connector_id,
                source_user_id=user.source_user_id or user.id or user.email,
                org_id=user.org_id or self.data_entities_processor.org_id,
                email=user.email,
                full_name=user.full_name or user.email,
                is_active=user.is_active if user.is_active is not None else True,
                title=user.title,
            )
            for user in users
            if user.email
        ]

    async def init(self) -> bool:
        try:
            config = await self.config_service.get_config(
                ConfigPaths.CONNECTOR_CONFIG_PATH.format(connector_id=self.connector_id)
            )
            if not config:
                await self._auth_error("Configuration not found", "CIFS configuration not found.")
                return False
            auth = config.get("auth") or {}
            if not auth.get("password"):
                await self._auth_error("Credentials missing", "CIFS password is required.")
                return False
            self.configured_share = (auth.get("share") or "").strip() or None
            await self._load_creator_email()
            client = await CifsClient.build_from_services(
                logger=self.logger,
                config_service=self.config_service,
                connector_instance_id=self.connector_id,
                public_only=public_only_for_scope(self.scope),
            )
            self.data_source = CifsDataSource(client)
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, self.filter_key, self.connector_id, self.logger
            )
            return True
        except DialectError as exc:
            await self._auth_error("Wrong dialect", str(exc))
            return False
        except NetworkShareAuthError as exc:
            await self._auth_error("Authentication failed", str(exc))
            return False
        except SecretUnavailable:
            raise
        except Exception as exc:
            self.logger.exception("CIFS init failed")
            await self._auth_error("Connection failed", str(exc))
            return False

    async def test_connection_and_access(self) -> bool:
        if not self.data_source:
            return False
        try:
            share = self.configured_share
            if share:
                await self.data_source.list_directory(share, "")
            else:
                await self.data_source.list_shares()
            return True
        except (DialectError, NetworkShareAuthError, DirectoryListingError, ShareListingError, OSError, FileNotFoundError) as exc:
            await self._auth_error("Connection test failed", str(exc))
            if is_source_outage(exc):
                raise
            return False

    async def get_signed_url(self, record: Record) -> str | None:
        return None

    async def stream_record(
        self, record: Record, user_id: str | None = None, convertTo: str | None = None
    ) -> StreamingResponse:
        return await stream_file(
            data_source=self.data_source,
            record=record,
            display_name=self.display_name,
            logger=self.logger,
        )

    async def run_sync(self) -> None:
        try:
            await self._sync(prune=True)
        except NetworkShareAuthError as exc:
            # The walk stops on a refused sign-in and removes nothing; say so, then fail the run.
            await self._auth_error("Sign-in refused", str(exc))
            raise
        except ShareWalkIncompleteError as exc:
            title = (
                "Sync could not read the share"
                if self._last_walk is not None and self._last_walk.unreadable
                else "Some folders could not be read"
            )
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.ERROR,
                title=self._notification_title(title),
                message=exc.message,
                payload={"connectorId": self.connector_id, "connectorName": Connectors.CIFS.value},
            )
            raise

    async def run_incremental_sync(self) -> None:
        # The scheduler calls run_sync. There is no change journal, and a
        # rename keeps timestamps, so this is the same complete listing.
        await self.run_sync()

    async def _sync(self, *, prune: bool) -> None:
        self._last_walk = None
        if not self.data_source:
            raise ConnectionError("CIFS connector is not initialized.")
        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service, self.filter_key, self.connector_id, self.logger
        )
        await self._ensure_scope_edges()
        if not self.configured_share:
            self.logger.warning("No CIFS share is configured")
            return
        shares = [self.configured_share]
        await create_share_groups(
            share_names=shares,
            processor=self.data_entities_processor,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            permissions=await share_permissions(self),
            description_prefix="CIFS share",
        )
        report = await walk_shares(
            data_source=self.data_source,
            processor=self.data_entities_processor,
            mapper=self.mapper,
            logger=self.logger,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            batch_size=self.batch_size,
            scope=self.scope,
            created_by=self.created_by,
            creator_email=self.creator_email,
            shares=shares,
            sync_filters=self.sync_filters,
            indexing_filters=self.indexing_filters,
            record_sync_point=self.record_sync_point,
            prune=prune,
        )
        self._last_walk = report
        if report.complete:
            # Only a walk that read everything knows a pattern matched nothing.
            replace_action_item(self, FOLDER_FILTER_UNMATCHED_CODE, report.unmatched_patterns_item())
        if report.unreadable:
            raise ShareWalkIncompleteError(
                f"Nothing could be listed in {', '.join(report.unreadable)}. "
                "Check that the server is reachable and the account still has access."
            )
        if report.unread:
            count = len(report.unread)
            raise ShareWalkIncompleteError(
                f"{count} {'folder or file' if count == 1 else 'folders or files'} could not be read. "
                "What was synced from them before was kept; the next sync tries them again."
            )

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """Only a walk that read everything may let a full sync unlink what it did not see."""
        report = getattr(self, "_last_walk", None)
        return report.coverage() if report is not None else FullSyncCoverage(complete=False)

    def handle_webhook_notification(self, notification: dict) -> None:
        raise NotImplementedError("CIFS change notify is not a webhook strategy")

    async def cleanup(self) -> None:
        if self.data_source:
            await self.data_source.close()
        self.data_source = None
        await self._release_thread_lease()

    async def requeue_records(self, records: list[Record]) -> None:
        if not self.data_source:
            raise ConnectionError("CIFS connector is not initialized.")
        await requeue_parked_records(
            data_source=self.data_source,
            processor=self.data_entities_processor,
            records=records,
            indexing_filters=self.indexing_filters,
            logger=self.logger,
        )

    async def reindex_records(self, record_results: list[Record]) -> None:
        if not self.data_source:
            raise ConnectionError("CIFS connector is not initialized.")
        await reindex_records(
            data_source=self.data_source,
            processor=self.data_entities_processor,
            mapper=self.mapper,
            records=record_results,
            connector_name=self.connector_name,
            connector_id=self.connector_id,
            scope=self.scope,
            created_by=self.created_by,
            creator_email=self.creator_email,
            indexing_filters=self.indexing_filters,
            logger=self.logger,
        )

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: str | None = None,
        cursor: str | None = None,
    ) -> FilterOptionsResponse:
        raise ValueError(f"Unsupported filter key: {filter_key}")

    async def _ensure_scope_edges(self) -> None:
        if self.scope == ConnectorScope.TEAM.value:
            await self.data_entities_processor.ensure_team_app_edge(self.connector_id)
            return
        if not self.created_by:
            return
        creator = await self.data_entities_processor.get_user_by_user_id(self.created_by, org_id=self.data_entities_processor.org_id)
        if creator and getattr(creator, "email", None):
            await self.data_entities_processor.on_new_app_users(self.get_app_users([creator]))

    def _notification_title(self, event: str) -> str:
        label = Connectors.CIFS.value
        name = self.connector_instance_name
        return f"{label} ({name}): {event}" if name and name != label else f"{label}: {event}"

    async def _auth_error(self, title: str, message: str) -> None:
        await self.notify(
            type=NotificationType.CONNECTOR_AUTH_ERROR,
            severity=NotificationSeverity.ERROR,
            title=self._notification_title(title),
            message=message,
            payload={"connectorId": self.connector_id, "connectorName": Connectors.CIFS.value},
        )

    @classmethod
    async def create_connector(
        cls,
        logger: Logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        data_entities_processor: DataSourceEntitiesProcessor,
        **kwargs: object,
    ) -> CifsConnector:
        # ConnectorFactory builds and initializes the processor from processor_cls.
        # Building a second one here orphaned the factory's, and its Redis connection.
        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            kwargs.get("scope") or ConnectorScope.PERSONAL.value,
            kwargs.get("created_by") or "",
        )
