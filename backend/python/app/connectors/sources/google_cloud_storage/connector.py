"""
Google Cloud Storage Connector

Connector for synchronizing data from Google Cloud Storage buckets. This connector
uses the native GCS API with service account authentication.
"""

import asyncio
import logging
import mimetypes
import re
import uuid
from collections.abc import Collection, Mapping
from datetime import datetime, timezone
from itertools import accumulate
from logging import Logger
from typing import Any
from urllib.parse import unquote

from aiolimiter import AsyncLimiter
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    AppGroups,
    Connectors,
    MimeTypes,
    OriginTypes,
    PermissionModel,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.address_policy import public_only_for_scope
from app.connectors.core.constants import CONNECTOR_GCS_INFO, IconPaths
from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.sync_point.sync_point import (
    FailedItems,
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
    listing_checkpoint,
)
from app.connectors.core.registry.auth_builder import (
    AuthBuilder,
    AuthType,
)
from app.connectors.core.registry.folder_scope import (
    AwaitsItsMarker,
    FolderScope,
    clean_up_scope,
    file_record_by_revision,
    folder_record_name,
    folders_above,
    holds_a_file,
    listed_record_ids,
    folder_marker_revision,
    is_folder_record,
    legacy_marker_id,
    legacy_marker_record,
    moves_not_yet_saved,
    occupant_awaits_its_marker,
    marker_folder_path,
    marker_may_follow,
    marker_record_yet_to_move_to,
    path_in_container,
    recorded_record_ids,
    remove_deselected_containers,
    remove_records_not_listed,
    with_leading_slash_prefixes,
)
from app.connectors.core.registry.connector_builder import (
    AuthField,
    CommonFields,
    ConnectorBuilder,
    ConnectorScope,
    DocumentationLink,
    SyncStrategy,
)
from app.connectors.core.registry.types import FileContentValidationRule, ValidationRuleType
from app.connectors.core.registry.filters import (
    FilterCategory,
    FilterCollection,
    FilterField,
    FilterOption,
    FilterOptionsResponse,
    FilterType,
    IndexingFilterKey,
    MultiselectOperator,
    OptionSourceType,
    SyncFilterKey,
    extension_passes_filter,
    included_names,
    load_connector_filters,
    name_passes_filter,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.sources.google_cloud_storage.common.apps import GCSApp
from app.models.entities import (
    AppUser,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    User,
)
from app.models.permission import Permission
from app.services.notification.types import (
    NotificationSeverity,
    NotificationType,
)
from app.sources.client.gcs.gcs import GCSClient, GCSResponse
from app.sources.external.gcs.gcs import GCSDataSource
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    is_source_outage,
    map_source_status,
    not_found_at_source,
    to_stream_error,
)
from app.services.graph_db.common.record_visibility import in_connector_trash
from app.utils.api_call import ApiCallError
from app.utils.error_class import (
    log_failure,
    log_skipped_failure,
    log_skipped_part,
    skipped_part_level,
)
from app.utils.logging_fields import log_event
from app.utils.streaming import create_stream_record_response, stream_content
from app.utils.time_conversion import datetime_to_epoch_ms, get_epoch_timestamp_in_ms

# A file link works for at most one hour; the bucket checks the expiry when the download starts.
_SIGNED_URL_LIFETIME_SECONDS = 3600

_STATUS_CODES = {
    HttpStatusCode.UNAUTHORIZED.value: "Unauthorized",
    HttpStatusCode.FORBIDDEN.value: "Forbidden",
    HttpStatusCode.NOT_FOUND.value: "NotFound",
}
_NOT_FOUND = "NotFound"
_FORBIDDEN = "Forbidden"
_UNAUTHORIZED = "Unauthorized"
_REFUSED_CODES = {_FORBIDDEN, _UNAUTHORIZED}
# Only a 403 is fixed by an IAM grant; a 401 means Google rejected the credentials themselves.
_GRANT_HINT = "Give the service account storage.objects.list and storage.objects.get on {what}."
_CREDENTIALS_HINT = "Google rejected the service account's credentials (Unauthorized); check its key."


def _access_hints(codes: Collection[str], what: str) -> list[str]:
    """The fix for each kind of refusal among ``codes``: an IAM grant for Forbidden, the key for Unauthorized."""
    hints = []
    if _FORBIDDEN in codes:
        hints.append(_GRANT_HINT.format(what=what))
    if _UNAUTHORIZED in codes:
        hints.append(_CREDENTIALS_HINT)
    return hints


def _outage_error(codes: Collection[str]) -> ApiCallError | None:
    """An ApiCallError for the status when every code is an outage (rate limit, 5xx), else None.

    A connection test that fails only on outages must say so, not "verify your credentials".
    """
    statuses = [int(c[4:]) for c in codes if re.fullmatch(r"HTTP\d{3}", c)]
    if not codes or len(statuses) != len(codes):
        return None
    error = ApiCallError(f"Google Cloud Storage answered HTTP {statuses[0]}", statuses[0])
    return error if all(is_source_outage(ApiCallError("", s)) for s in statuses) else None


def _problem_reason(code: str) -> str:
    """Why a bucket or folder is skipped: the service account is refused, it does not exist, or the listing failed."""
    if code in _REFUSED_CODES:
        return "access_denied"
    return "not_found" if code == _NOT_FOUND else "not_listed"


def _named(found: Mapping[str, str], limit: int = 10) -> str:
    """"a (Forbidden), b (NotFound)", at most ``limit`` of them, then "and N more"."""
    items = sorted(found.items())
    shown = ", ".join(f"{name} ({code})" for name, code in items[:limit])
    return f"{shown} and {len(items) - limit} more" if len(items) > limit else shown


def _gcs_error_code(response: object) -> str:
    """The short code of a failed GCS response ("Forbidden", "NotFound"), never its message.

    Google's message carries the request URL, the project and sometimes the service
    account, so only a code is shown to users and written to logs. The HTTP status wins;
    the leading status of the message is the fallback for a response without one.
    """
    status = getattr(response, "status_code", None)
    if not isinstance(status, int):
        text = str(getattr(response, "error", "") or "").strip()
        if text.startswith("Bucket not found"):
            return _NOT_FOUND
        found = re.match(r"(?:GCS API error: )?(\d{3})\b", text)
        status = int(found.group(1)) if found else None
    if status is None:
        return "Error"
    return _STATUS_CODES.get(status, f"HTTP{status}")


# Default connector endpoint for signed URL generation
DEFAULT_CONNECTOR_ENDPOINT = "http://localhost:8000"

# Base URL for Google Cloud Console
GCS_CONSOLE_BASE_URL = "https://console.cloud.google.com/storage/browser"

# When sync targets explicit buckets without a prior list response, fetch each bucket's
# metadata instead of listing every bucket in the project.
_MAX_BUCKETS_FOR_PER_PROPERTY_TIMESTAMP_FETCH = 128


def _gcs_datetime_to_epoch_ms(value: datetime | str | None) -> int | None:
    """Parse GCS timestamps (ISO strings from GCSDataSource or datetime in tests/mocks)."""
    return datetime_to_epoch_ms(value) if value is not None else None


def _gcs_bucket_source_timestamps_ms_from_api_buckets(
    api_buckets: list[dict[str, Any]] | None, target_names: set[str]
) -> dict[str, tuple[int | None, int | None]]:
    """Map bucket name -> (source_created_ms, source_updated_ms) from list_buckets payload."""
    out: dict[str, tuple[int | None, int | None]] = {}
    if not api_buckets or not target_names:
        return out
    for b in api_buckets:
        name = b.get("name")
        if not name or name not in target_names:
            continue
        created_ms = _gcs_datetime_to_epoch_ms(b.get("time_created"))
        updated_ms = _gcs_datetime_to_epoch_ms(b.get("updated"))
        if created_ms is None and updated_ms is not None:
            created_ms = updated_ms
        if updated_ms is None and created_ms is not None:
            updated_ms = created_ms
        if created_ms is not None or updated_ms is not None:
            out[name] = (created_ms, updated_ms)
    return out


def get_file_extension(key: str) -> str | None:
    """Extracts the extension from a GCS key."""
    if "." in key:
        parts = key.split(".")
        if len(parts) > 1:
            return parts[-1].lower()
    return None


def get_parent_path_from_key(key: str) -> str | None:
    """Extracts the parent path from a GCS key (without leading slash).

    For a key like 'a/b/c/file.txt', returns 'a/b/c'
    For a key like 'a/b/c/', returns 'a/b'
    """
    if not key:
        return None
    # Remove leading slash and trailing slash (if present)
    normalized_key = key.lstrip("/").rstrip("/")
    if not normalized_key or "/" not in normalized_key:
        return None
    parent_path = "/".join(normalized_key.split("/")[:-1])
    return parent_path if parent_path else None


def get_folder_path_segments_from_key(key: str) -> list[str]:
    """Derives folder path segments from a GCS key for hierarchy creation.

    GCS, like S3, represents folders implicitly via object keys.
    For each file key (e.g. a/b/c/file.txt), this returns the folder
    path segments that must exist:

    Example:
        'a/b/c/file.txt' -> ['a', 'a/b', 'a/b/c']
        'file.txt'       -> []
    """
    if not key:
        return []

    normalized = key.lstrip("/").rstrip("/")
    if not normalized or "/" not in normalized:
        return []

    parts = normalized.split("/")
    # The last part is the file (or folder key), so we only want to accumulate the directory parts.
    if len(parts) <= 1:
        return []
    return list(accumulate(parts[:-1], lambda acc, part: f"{acc}/{part}"))


def get_mimetype_for_gcs(key: str, *, is_folder: bool = False) -> str:
    """Determines the correct MimeTypes string value for a GCS object."""
    if is_folder:
        return MimeTypes.FOLDER.value

    mime_type_str, _ = mimetypes.guess_type(key)
    if mime_type_str:
        try:
            return MimeTypes(mime_type_str).value
        except ValueError:
            return MimeTypes.BIN.value
    return MimeTypes.BIN.value


def parse_parent_external_id(parent_external_id: str) -> tuple[str, str | None]:
    """Parse parent_external_id to extract bucket_name and normalized path.

    Args:
        parent_external_id: External ID in format "bucket_name/path" or just "bucket_name"

    Returns:
        A tuple of (bucket_name, normalized_path) where normalized_path is None
        if parent_external_id contains only a bucket name.
    """
    if "/" in parent_external_id:
        parts = parent_external_id.split("/", 1)
        bucket_name = parts[0]
        path = parts[1]
        path = path.lstrip("/")
        if path and not path.endswith("/"):
            path = path + "/"
        return bucket_name, path
    else:
        bucket_name = parent_external_id
        return bucket_name, None


def get_parent_weburl_for_gcs(parent_external_id: str) -> str:
    """Generate webUrl for a GCS directory based on parent external_id.

    Args:
        parent_external_id: External ID in format "bucket_name/path" or just "bucket_name"

    Returns:
        Console URL for the directory
    """
    bucket_name, path = parse_parent_external_id(parent_external_id)
    if path:
        return f"{GCS_CONSOLE_BASE_URL}/{bucket_name}/{path}"
    else:
        return f"{GCS_CONSOLE_BASE_URL}/{bucket_name}"


def get_parent_path_for_gcs(parent_external_id: str) -> str | None:
    """Extract directory path from GCS parent external_id.

    Args:
        parent_external_id: External ID in format "bucket_name/path" or just "bucket_name"

    Returns:
        Directory path without bucket name prefix, or None for root directories
    """
    if "/" in parent_external_id:
        parts = parent_external_id.split("/", 1)
        directory_path = parts[1]
        if directory_path and not directory_path.endswith("/"):
            directory_path = directory_path + "/"
        return directory_path
    else:
        return None


class GCSDataSourceEntitiesProcessor(DataSourceEntitiesProcessor):
    """GCS processor that extends the base processor with GCS-specific placeholder record logic."""

    def __init__(
        self,
        logger: Logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
    ) -> None:
        super().__init__(logger, data_store_provider, config_service)

    def _create_placeholder_parent_record(
        self,
        parent_external_id: str,
        parent_record_type: RecordType,
        record: Record,
        record_name: str | None = None,
        record_group_type: str | None = None,
        external_record_group_id: str | None = None,
    ) -> Record:
        """
        Create a placeholder parent record with GCS-specific weburl and path.
        """
        parent_record = super()._create_placeholder_parent_record(
            parent_external_id,
            parent_record_type,
            record,
            record_name=record_name,
            record_group_type=record_group_type,
            external_record_group_id=external_record_group_id,
        )

        if parent_record_type == RecordType.FILE and isinstance(parent_record, FileRecord):
            weburl = get_parent_weburl_for_gcs(parent_external_id)
            path = get_parent_path_for_gcs(parent_external_id)
            parent_record.weburl = weburl
            parent_record.path = path
            parent_record.is_internal = True
            parent_record.hide_weburl = True

        return parent_record


@ConnectorBuilder("GCS")\
    .in_group(AppGroups.GOOGLE_CLOUD.value)\
    .with_description("Sync files and folders from Google Cloud Storage")\
    .with_info(CONNECTOR_GCS_INFO)\
    .with_categories(["Storage"])\
    .with_scopes([ConnectorScope.PERSONAL.value, ConnectorScope.TEAM.value])\
    .with_permission_model(PermissionModel.APP_LEVEL)\
    .with_auth([
        AuthBuilder.type(AuthType.ACCESS_KEY).fields([
            AuthField(
                name="serviceAccountJson",
                display_name="Service Account JSON",
                placeholder="Click to upload service account JSON file",
                description="Upload your Service Account JSON key file from Google Cloud Console. Go to IAM & Admin > Service Accounts > Keys to create one.",
                field_type="FILE",
                accepted_file_types=[".json"],
                validation_rules=[
                    FileContentValidationRule(
                        type=ValidationRuleType.JSON_VALID,
                        error_message="File must be valid JSON.",
                    ),
                    FileContentValidationRule(
                        type=ValidationRuleType.JSON_HAS_FIELDS,
                        required_fields=["type", "client_id", "project_id"],
                        error_message="Missing required fields: {missing}",
                    ),
                    FileContentValidationRule(
                        type=ValidationRuleType.JSON_FIELD_EQUALS,
                        field="type",
                        value="service_account",
                        error_message=(
                            "This is not a Google Cloud Service Account JSON file. "
                            "The 'type' field must be 'service_account'."
                        ),
                    ),
                ],
                is_secret=True
            ),
        ])
    ])\
    .configure(lambda builder: builder
        .with_icon(IconPaths.connector_icon(Connectors.GCS.value))
        .add_documentation_link(DocumentationLink(
            "GCS Service Account Setup",
            "https://cloud.google.com/iam/docs/service-accounts-create",
            "setup"
        ))
        .add_documentation_link(DocumentationLink(
            'Pipeshub Documentation',
            'https://docs.pipeshub.com/connectors/gcs/gcs',
            'pipeshub'
        ))
        .add_filter_field(FilterField(
            name="buckets",
            display_name="Bucket Names",
            filter_type=FilterType.MULTISELECT,
            category=FilterCategory.SYNC,
            description="Select specific GCS buckets to sync",
            option_source_type=OptionSourceType.DYNAMIC,
            default_operator=MultiselectOperator.IN.value
        ))
        .add_filter_field(CommonFields.folder_paths_filter("bucket"))
        .add_filter_field(CommonFields.file_extension_filter())
        .add_filter_field(CommonFields.modified_date_filter("Filter files and folders by modification date."))
        .add_filter_field(CommonFields.created_date_filter("Filter files and folders by creation date."))
        .add_filter_field(CommonFields.enable_manual_sync_filter())
        .with_sync_strategies([SyncStrategy.SCHEDULED, SyncStrategy.MANUAL])
        .with_scheduled_config(True, 60)
        .with_sync_support(True)
        .with_agent_support(True)
    )\
    .build_decorator()
class GCSConnector(BaseConnector):
    """
    Connector for synchronizing data from Google Cloud Storage buckets.
    """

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
            app=GCSApp(connector_id),
            logger=logger,
            data_entities_processor=data_entities_processor,
            data_store_provider=data_store_provider,
            config_service=config_service,
            connector_id=connector_id,
            scope=scope,
            created_by=created_by,
        )

        self.connector_name = Connectors.GCS
        self.connector_id = connector_id
        self.filter_key = "gcs"

        # Initialize sync point for tracking record changes
        def _create_sync_point(sync_data_point_type: SyncDataPointType) -> SyncPoint:
            return SyncPoint(
                connector_id=self.connector_id,
                org_id=self.data_entities_processor.org_id,
                sync_data_point_type=sync_data_point_type,
                data_store_provider=self.data_store_provider,
            )

        self.record_sync_point = _create_sync_point(SyncDataPointType.RECORDS)

        self.data_source: GCSDataSource | None = None
        self.batch_size = 100
        self.rate_limiter = AsyncLimiter(50, 1)  # 50 requests per second
        # Records moved during this listing, with the external id each had before:
        # two new copies of a deleted object must not both take its record before
        # the batch naming it is saved, and the save needs the old id to move it.
        self._moved_record_ids: dict[str, str] = {}
        # Raw-key IDs (``legacy_marker_id``) whose record a marker of this run found its own.
        self._legacy_markers_found: set[str] = set()
        # Raw-key IDs whose marker failed this run: still that marker's, no other folder takes them.
        self._failed_legacy_ids: set[str] = set()
        # Folder IDs the folder markers of this listing were saved under, per bucket.
        self._listed_marker_ids: set[str] = set()
        # Buckets whose listing resumed from a saved position: the markers before it are unseen.
        self._resumed_buckets: set[str] = set()
        # Folder IDs this listing found clear of a marker record yet to move to them, per bucket.
        self._parents_checked: set[str] = set()
        # Folder IDs of the folder markers this listing reached, saved or not, per bucket.
        self._seen_marker_folders: set[str] = set()
        # Folder IDs of the folder markers set aside until the listing's end, per bucket.
        self._parked_marker_folders: set[str] = set()
        # The prefix each bucket's listing lists.
        self._listing_prefixes: dict[str, str] = {}
        self.bucket_name: str | None = None
        self.project_id: str | None = None
        # Part of the source was not read (a bucket, a listing, a bucket group, or a folder or batch write failed).
        self._sync_incomplete = False
        # Per run: bucket -> (why it was skipped, the error code). Their records are kept.
        self._bucket_problems: dict[str, tuple[str, str]] = {}
        # Per run: a listed folder the account cannot read, "bucket/folder/" -> (why, code), while the bucket's other folders sync.
        self._folder_problems: dict[str, tuple[str, str]] = {}
        self._prefix_problems: dict[tuple[str, str], tuple[str, str]] = {}

        # Initialize filter collections
        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A sync that skipped a bucket, a listing or a bucket group after an error, or failed to
        write a parent folder or a batch, did not read everything, so a full sync then unlinks
        nothing it did not see."""
        return FullSyncCoverage(complete=not self._sync_incomplete)

    def get_app_users(self, users: list[User]) -> list[AppUser]:
        """Convert User objects to AppUser objects for GCS connector."""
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
        """Initializes the GCS client using credentials from the config service."""
        config = await self.config_service.get_config(
            f"/services/connectors/{self.connector_id}/config"
        )
        if not config:
            self.logger.error("GCS configuration not found.")
            return False

        auth_config = config.get("auth", {})
        service_account_json = auth_config.get("serviceAccountJson")
        self.bucket_name = auth_config.get("bucket")

        if not service_account_json:
            self.logger.error("GCS service account JSON not found in configuration.")
            return False

        try:
            client = await GCSClient.build_from_services(
                logger=self.logger,
                config_service=self.config_service,
                connector_instance_id=self.connector_id,
                public_only=public_only_for_scope(self.scope),
            )
            self.data_source = GCSDataSource(client)
            self.project_id = client.get_project_id()

            # Load connector filters
            self.sync_filters, self.indexing_filters = await load_connector_filters(
                self.config_service, "gcs", self.connector_id, self.logger
            )

            self.logger.info("GCS client initialized successfully.")
            return True
        except Exception as e:
            self.logger.error(f"Failed to initialize GCS client: {e}", exc_info=True)
            return False

    def _generate_web_url(self, bucket_name: str, normalized_key: str) -> str:
        """Generate the web URL for a GCS object."""
        # URL encode the key for the console URL
        return f"{GCS_CONSOLE_BASE_URL}/{bucket_name}/{normalized_key}"

    def _generate_parent_web_url(self, parent_external_id: str) -> str:
        """Generate the web URL for a GCS parent folder/directory."""
        return get_parent_weburl_for_gcs(parent_external_id)

    async def run_sync(self) -> None:
        """Runs a full synchronization from buckets."""
        self.logger.info("Starting GCS full sync.")

        if not self.data_source:
            raise ConnectionError("GCS connector is not initialized.")
        self._sync_incomplete = False
        self._bucket_problems = {}
        self._folder_problems = {}
        self._prefix_problems = {}

        # Reload sync and indexing filters to pick up configuration changes
        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service, self.filter_key, self.connector_id, self.logger
        )

        if self.scope == ConnectorScope.TEAM.value:
            await self.data_entities_processor.ensure_team_app_edge(
                self.connector_id
            )
        else:
            # Personal: create user-app edge only for the creator
            if self.created_by:
                creator_user = await self.data_entities_processor.get_user_by_user_id(self.created_by, org_id=self.data_entities_processor.org_id)
                if creator_user and getattr(creator_user, "email", None):
                    app_users = self.get_app_users([creator_user])
                    await self.data_entities_processor.on_new_app_users(app_users)
                else:
                    self.logger.warning(
                        "Creator user not found or has no email for created_by %s; skipping user-app edges.",
                        self.created_by,
                    )
            else:
                self.logger.warning(
                    "Personal connector has no created_by; skipping user-app edges."
                )

        # Get sync filters
        sync_filters = self.sync_filters if hasattr(self, 'sync_filters') and self.sync_filters else FilterCollection()

        # Get bucket filter if specified
        selected_buckets = included_names(sync_filters, "buckets")
        if not self.bucket_name:
            await remove_deselected_containers(
                self.data_entities_processor, self.config_service, self.connector_id, "buckets", sync_filters, self.logger
            )

        # List all buckets or use configured bucket
        buckets_to_sync: list[str] = []
        buckets_list_payload: list[dict[str, Any]] | None = None
        if self.bucket_name:
            buckets_to_sync = [self.bucket_name]
            self.logger.info(f"Using configured bucket: {self.bucket_name}")
        elif selected_buckets:
            buckets_to_sync = selected_buckets
            self.logger.info(f"Using filtered buckets: {buckets_to_sync}")
        else:
            self.logger.info("Listing all buckets...")
            buckets_response = await self.data_source.list_buckets()
            if not buckets_response.success:
                await self._fail_listing_buckets(buckets_response)

            buckets_data = buckets_response.data
            if buckets_data and "Buckets" in buckets_data:
                buckets_list_payload = buckets_data["Buckets"]
                buckets_to_sync = [
                    bucket.get("name") for bucket in buckets_list_payload
                    if name_passes_filter(sync_filters, "buckets", bucket.get("name"))
                ]
                self.logger.info(f"Found {len(buckets_to_sync)} bucket(s) to sync")
            else:
                self.logger.warning("No buckets found")
                return

        target_names = {n for n in buckets_to_sync if n}
        bucket_ts_map = _gcs_bucket_source_timestamps_ms_from_api_buckets(
            buckets_list_payload, target_names
        )
        if buckets_list_payload is None and target_names:
            try:
                names_for_ts = sorted(n for n in target_names if n)
                if (
                    names_for_ts
                    and len(names_for_ts) <= _MAX_BUCKETS_FOR_PER_PROPERTY_TIMESTAMP_FETCH
                ):
                    rows: list[dict[str, Any]] = []
                    for bname in names_for_ts:
                        one = await self.data_source.get_bucket_properties(bname)
                        if one.success and one.data:
                            rows.append(one.data)
                    if rows:
                        bucket_ts_map = _gcs_bucket_source_timestamps_ms_from_api_buckets(
                            rows, target_names
                        )
                    else:
                        extra = await self.data_source.list_buckets()
                        if extra.success and extra.data and "Buckets" in extra.data:
                            bucket_ts_map = _gcs_bucket_source_timestamps_ms_from_api_buckets(
                                extra.data["Buckets"], target_names
                            )
                else:
                    extra = await self.data_source.list_buckets()
                    if extra.success and extra.data and "Buckets" in extra.data:
                        bucket_ts_map = _gcs_bucket_source_timestamps_ms_from_api_buckets(
                            extra.data["Buckets"], target_names
                        )
            except Exception as e:
                self.logger.warning(
                    f"Failed to fetch bucket timestamps: {e}"
                )

        # Create record groups for buckets first
        await self._create_record_groups_for_buckets(buckets_to_sync, bucket_ts_map)

        # Sync each bucket
        self.progress.set_units("bucket", 0, sum(1 for b in buckets_to_sync if b))
        for bucket_name in buckets_to_sync:
            if not bucket_name:
                continue
            try:
                self.logger.debug(f"Syncing bucket: {bucket_name}")
                await self._sync_bucket(bucket_name)
            except Exception as e:
                # The text of a Google or network error can name the project, the account or a URL.
                log_skipped_failure(
                    self.logger, "connector.bucket_sync_failed", e, include_error_text=False,
                    connector_id=self.connector_id, bucket=bucket_name,
                )
                self._sync_incomplete = True
                self._bucket_problems.setdefault(bucket_name, ("sync_failed", type(e).__name__))
                continue
            finally:
                self.progress.advance_units("bucket")

        await self._report_bucket_problems([b for b in buckets_to_sync if b])
        self.logger.info("GCS full sync completed.")

    async def _fail_listing_buckets(self, response: GCSResponse) -> None:
        """Tell the user the bucket list failed (code only) and fail the run; no record is touched."""
        code = _gcs_error_code(response)
        self._sync_incomplete = True
        await self.notify(
            type=NotificationType.CONNECTOR_SYNC_ERROR,
            severity=NotificationSeverity.ERROR,
            title=self._notification_title("Failed to list buckets"),
            message=f"Failed to list buckets ({code}). Check the service account, or name the "
            "buckets in the Bucket Names filter so the account does not need to list them.",
        )
        raise ConnectionError(f"Failed to list GCS buckets ({code})")

    async def _report_bucket_problems(self, attempted: list[str]) -> None:
        """One notice per kind of bucket problem this run had; fail the run only if no bucket synced.

        A bucket Google refused, could not list or failed to sync is skipped and the run goes
        on: its records are kept and the run ends partial, so the next full sync tries it again.
        A folder of a bucket that cannot be read is skipped on its own while the bucket's other
        folders sync. Each skipped bucket or folder gets one WARNING line (name and error code)
        and appears by name and error code in the notice; Google's message text is never shown.
        """
        def names(reason: str) -> str:
            return _named({b: code for b, (why, code) in self._bucket_problems.items() if why == reason})

        for bucket, (reason, code) in sorted({**self._bucket_problems, **self._folder_problems}.items()):
            log_event(
                self.logger, "connector.bucket_skipped", level=logging.WARNING,
                connector_id=self.connector_id, bucket=bucket, reason=reason, error_code=code,
            )
        refused = {code for why, code in self._bucket_problems.values() if why == "access_denied"}
        notices = (
            ("access_denied", "Some buckets cannot be read", "The service account cannot read {names}, so they were "
             "skipped. " + " ".join(_access_hints(refused, "them"))),
            ("not_found", "Some buckets were not found", "Google reports no such bucket: {names}. They were skipped; "
             "check the bucket names. Their files are kept."),
            ("not_listed", "Some buckets could not be listed", "Could not list {names}, so they were skipped. "
             "Their files are kept and the next sync retries them."),
            ("sync_failed", "Some buckets failed to sync", "These buckets failed to sync and were skipped: {names}. "
             "Their files are kept and the next sync retries them."),
        )
        for reason, title, message in notices:
            if any(why == reason for why, _ in self._bucket_problems.values()):
                await self.notify(
                    type=NotificationType.CONNECTOR_SYNC_ERROR,
                    severity=NotificationSeverity.ERROR,
                    title=self._notification_title(title),
                    message=message.format(names=names(reason)),
                )
        if self._folder_problems:
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title("Some folders could not be read"),
                message=f"These folders were skipped, the rest of their bucket synced: "
                f"{_named({f: code for f, (_, code) in self._folder_problems.items()})}. "
                "Their files are kept and the next sync retries them.",
            )
        if attempted and all(b in self._bucket_problems for b in attempted):
            # Nothing was synced, so the run must not show as a success or a partial one.
            problems = _named({b: self._bucket_problems[b][1] for b in attempted})
            raise RuntimeError(f"GCS sync failed for bucket(s): {problems}")

    async def _create_record_groups_for_buckets(
        self,
        bucket_names: list[str],
        bucket_source_timestamps_ms: dict[str, tuple[int | None, int | None]] | None = None,
    ) -> None:
        """Create record groups for buckets with appropriate permissions.

        Processes buckets one at a time to avoid database lock contention issues.
        Includes retry logic with exponential backoff for transient errors.

        Args:
            bucket_names: GCS bucket names to sync.
            bucket_source_timestamps_ms: Optional map bucket name -> (created_ms, updated_ms)
                from list_buckets (time_created / updated) for knowledge hub dates.
        """
        if not bucket_names:
            return

        ts_map = bucket_source_timestamps_ms or {}

        successful_count = 0
        failed_buckets = []

        # Process each bucket individually to avoid lock contention
        for bucket_name in bucket_names:
            if not bucket_name:
                continue

            pair = ts_map.get(bucket_name)
            created_ms: int | None = None
            updated_ms: int | None = None
            if pair is not None:
                created_ms, updated_ms = pair

            record_group = RecordGroup(
                name=bucket_name,
                external_group_id=bucket_name,
                group_type=RecordGroupType.BUCKET,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                description=f"GCS Bucket: {bucket_name}",
                web_url=get_parent_weburl_for_gcs(bucket_name),
                source_created_at=created_ms,
                source_updated_at=updated_ms,
                inherit_permissions=True,
            )

            # Process each record group with retry logic
            max_retries = 3
            base_delay = 1.0  # seconds

            for attempt in range(max_retries):
                try:
                    await self.data_entities_processor.on_new_record_groups([(record_group, [])])
                    successful_count += 1
                    break
                except Exception as e:
                    error_str = str(e)
                    is_lock_timeout = "timeout waiting to lock" in error_str.lower() or "status=409" in error_str

                    if is_lock_timeout and attempt < max_retries - 1:
                        delay = base_delay * (2 ** attempt)  # Exponential backoff
                        self.logger.warning(
                            f"Lock timeout for bucket {bucket_name}, retrying in {delay}s "
                            f"(attempt {attempt + 1}/{max_retries})"
                        )
                        await asyncio.sleep(delay)
                    else:
                        log_skipped_part(
                            self.logger, e, f"Failed to create record group for bucket {bucket_name} "
                            f"after {attempt + 1} attempts: {e}"
                        )
                        failed_buckets.append(bucket_name)
                        self._sync_incomplete = True
                        break

        if successful_count > 0:
            self.logger.info(f"Created {successful_count} record group(s) for buckets")

        if failed_buckets:
            self.logger.warning(f"Failed to create record groups for {len(failed_buckets)} bucket(s): {failed_buckets}")

    def _get_date_filters(self) -> tuple[int | None, int | None, int | None, int | None]:
        """Extract date filter values from sync_filters."""
        modified_after_ms: int | None = None
        modified_before_ms: int | None = None
        created_after_ms: int | None = None
        created_before_ms: int | None = None

        modified_date_filter = self.sync_filters.get(SyncFilterKey.MODIFIED)
        if modified_date_filter and not modified_date_filter.is_empty():
            after_iso, before_iso = modified_date_filter.get_datetime_iso()
            if after_iso:
                after_dt = datetime.fromisoformat(after_iso).replace(tzinfo=timezone.utc)
                modified_after_ms = int(after_dt.timestamp() * 1000)
                self.logger.debug(f"Applying modified date filter: after {after_dt}")
            if before_iso:
                before_dt = datetime.fromisoformat(before_iso).replace(tzinfo=timezone.utc)
                modified_before_ms = int(before_dt.timestamp() * 1000)
                self.logger.debug(f"Applying modified date filter: before {before_dt}")

        created_date_filter = self.sync_filters.get(SyncFilterKey.CREATED)
        if created_date_filter and not created_date_filter.is_empty():
            after_iso, before_iso = created_date_filter.get_datetime_iso()
            if after_iso:
                after_dt = datetime.fromisoformat(after_iso).replace(tzinfo=timezone.utc)
                created_after_ms = int(after_dt.timestamp() * 1000)
                self.logger.debug(f"Applying created date filter: after {after_dt}")
            if before_iso:
                before_dt = datetime.fromisoformat(before_iso).replace(tzinfo=timezone.utc)
                created_before_ms = int(before_dt.timestamp() * 1000)
                self.logger.debug(f"Applying created date filter: before {before_dt}")

        return modified_after_ms, modified_before_ms, created_after_ms, created_before_ms

    async def _process_records_with_retry(
        self,
        records_with_permissions: list[tuple[FileRecord, list[Permission]]],
        max_retries: int = 3,
        base_delay: float = 1.0
    ) -> None:
        """Process records with retry logic for transient database errors.

        Args:
            records_with_permissions: List of (record, permissions) tuples to process
            max_retries: Maximum number of retry attempts
            base_delay: Base delay in seconds for exponential backoff
        """
        records, moves = [], []
        for record, permissions in records_with_permissions:
            moved_from = self._moved_record_ids.get(record.id)
            if moved_from and moved_from != record.external_record_id:
                moves.append((moved_from, record, permissions))
            else:
                records.append((record, permissions))
        for attempt in range(max_retries):
            try:
                # A move is saved in place, so its stored content moves with it;
                # on_new_records finds no record at the new key and leaves the
                # content at the old path. Moves go first so a new object at a
                # moved record's old key is not written onto that record. A retry
                # after a saved move writes the moved record where it already is.
                to_write, to_move = await moves_not_yet_saved(
                    self.data_entities_processor, self.connector_id, records, moves
                )
                if to_move:
                    await self.data_entities_processor.on_records_moved(to_move)
                if to_write:
                    await self.data_entities_processor.on_new_records(to_write)
                return
            except Exception as e:
                error_str = str(e)
                is_lock_timeout = "timeout waiting to lock" in error_str.lower() or "status=409" in error_str

                if is_lock_timeout and attempt < max_retries - 1:
                    delay = base_delay * (2 ** attempt)  # Exponential backoff
                    self.logger.warning(
                        f"Lock timeout processing {len(records_with_permissions)} records, "
                        f"retrying in {delay}s (attempt {attempt + 1}/{max_retries})"
                    )
                    await asyncio.sleep(delay)
                else:
                    self.logger.debug(
                        f"Failed to process {len(records_with_permissions)} records "
                        f"after {attempt + 1} attempts: {e}"
                    )
                    raise

    def _pass_date_filters(
        self,
        obj: dict,
        modified_after_ms: int | None = None,
        modified_before_ms: int | None = None,
        created_after_ms: int | None = None,
        created_before_ms: int | None = None
    ) -> bool:
        """Returns True if GCS object PASSES date filters (should be kept)."""
        key = obj.get("Key", "")
        is_folder = key.endswith("/")
        if is_folder:
            return True

        if not any([modified_after_ms, modified_before_ms, created_after_ms, created_before_ms]):
            return True

        last_modified = obj.get("LastModified")
        if not last_modified:
            return True

        obj_timestamp_ms = _gcs_datetime_to_epoch_ms(last_modified)
        if obj_timestamp_ms is None:
            return True

        if modified_after_ms and obj_timestamp_ms < modified_after_ms:
            self.logger.debug(f"Skipping {key}: modified {obj_timestamp_ms} before cutoff {modified_after_ms}")
            return False
        if modified_before_ms and obj_timestamp_ms > modified_before_ms:
            self.logger.debug(f"Skipping {key}: modified {obj_timestamp_ms} after cutoff {modified_before_ms}")
            return False

        # For GCS, we can also check TimeCreated (separate from updated / LastModified)
        time_created = obj.get("TimeCreated")
        created_timestamp_ms = _gcs_datetime_to_epoch_ms(time_created)
        if created_timestamp_ms is not None:
            if created_after_ms and created_timestamp_ms < created_after_ms:
                self.logger.debug(f"Skipping {key}: created {created_timestamp_ms} before cutoff {created_after_ms}")
                return False
            if created_before_ms and created_timestamp_ms > created_before_ms:
                self.logger.debug(f"Skipping {key}: created {created_timestamp_ms} after cutoff {created_before_ms}")
                return False

        return True

    async def _sync_bucket(self, bucket_name: str) -> None:
        """Sync a bucket, or only the folders the folder filter names."""
        sync_filters = self.sync_filters if hasattr(self, 'sync_filters') and self.sync_filters else FilterCollection()
        scope = FolderScope.from_filters(sync_filters)
        if not scope.is_everything:
            self.logger.debug(f"Folder filter for bucket {bucket_name}: {scope.describe()}")
        recorded = await recorded_record_ids(self.data_entities_processor, self.connector_id, bucket_name)
        listed: set[str] = set()
        unrecorded: list[dict] = []
        complete = True
        try:
            prefixes = await with_leading_slash_prefixes(
                scope.list_prefixes, lambda start: self._has_keys(bucket_name, start),
            )
        except Exception as e:
            log_skipped_part(self.logger, e, f"Could not look for keys with a leading slash in bucket {bucket_name}: {e}")
            prefixes, complete = scope.list_prefixes, False
        for prefix in prefixes:
            prefix_listed, prefix_complete = await self._sync_bucket_prefix(bucket_name, prefix, scope, recorded, unrecorded)
            listed |= prefix_listed
            complete = complete and prefix_complete
        self.logger.info("Listed the bucket", extra={"bucket": bucket_name, "records_listed": len(listed), "complete": complete})
        self._sort_listing_problems(bucket_name, prefixes)
        # One pass after every prefix: a rename into a folder listed later is
        # still stored under its old path until that folder is processed.
        if complete:
            await self._claim_records_of_gone_copies(bucket_name, unrecorded, listed)
            await remove_records_not_listed(
                self.data_entities_processor, self.connector_id, bucket_name, scope.list_prefixes, listed, self.logger
            )
        else:
            self.logger.info(f"Not removing records in bucket {bucket_name}: a listing did not cover every object")
            self._sync_incomplete = True
        await clean_up_scope(
            self.data_entities_processor, self.record_sync_point, self.connector_id, bucket_name, scope, self.logger
        )

    async def _has_keys(self, bucket_name: str, prefix: str) -> bool:
        """Whether any key of the bucket starts with ``prefix``; raises when the store does not say."""
        async with self.rate_limiter:
            response = await self.data_source.list_blobs(bucket_name=bucket_name, prefix=prefix, max_results=1)
        if not response.success:
            # An account allowed to list only some folders cannot read what lies outside them;
            # a gone bucket is left to the listing of its folders.
            if _gcs_error_code(response) in (_FORBIDDEN, _NOT_FOUND):
                return False
            raise ConnectionError(response.error or "Unknown error")
        contents = (response.data or {}).get("Contents") or []
        if not contents:
            if (response.data or {}).get("IsTruncated"):
                raise ConnectionError("A truncated page with no keys")
            return False
        return str(contents[0].get("Key", "")).startswith(prefix)

    def _sort_listing_problems(self, bucket_name: str, prefixes: list[str]) -> None:
        """A bucket whose every listed folder failed is skipped; a bucket with a readable folder only has the failed folders skipped."""
        failed = {p: self._prefix_problems.pop((bucket_name, p)) for p in prefixes if (bucket_name, p) in self._prefix_problems}
        if not failed:
            return
        if len(failed) == len(prefixes):
            self._bucket_problems.setdefault(bucket_name, next(iter(failed.values())))
            return
        for prefix, problem in failed.items():
            self._folder_problems[f"{bucket_name}/{prefix}"] = problem

    async def _claim_records_of_gone_copies(self, bucket_name: str, unrecorded: list[dict], listed: set[str]) -> None:
        """Process the unchanged objects that have no record of their own, when that is safe.

        The connectors take equal content at a new key for a move, so one record can
        stand for two keys. Before the removal pass deletes a record whose key is gone,
        a listed copy of its content takes it over. A copy whose content is held by a
        key that is still listed, or by another bucket, is left alone, so the record
        does not move back and forth between two live keys.
        """
        prefix = f"{bucket_name}/"
        for obj in unrecorded:
            key = obj.get("Key", "")
            holder = None
            try:
                revision = self._get_gcs_revision_id(obj)
                holder = (
                    await file_record_by_revision(self.data_entities_processor, self.connector_id, revision)
                    if revision else None
                )
                if holder is not None:
                    held_at = holder.external_record_id or ""
                    if not held_at.startswith(prefix) or held_at in listed:
                        continue
                segments = get_folder_path_segments_from_key(key)
                if segments:
                    await self._ensure_parent_folders_exist(bucket_name, segments)
                record, permissions = await self._process_gcs_object(obj, bucket_name)
                if record:
                    await self._process_records_with_retry([(record, permissions)])
                elif holder is not None:
                    listed.add(held_at)
            except Exception as e:
                log_skipped_part(self.logger, e, f"Error giving {key} the record of its content: {e}")
                if holder is not None:
                    # Keep the record rather than delete content that is still listed.
                    listed.add(holder.external_record_id or "")

    async def _sync_bucket_prefix(
        self, bucket_name: str, prefix: str, scope: FolderScope, recorded: Mapping[str, str], unrecorded: list[dict],
    ) -> tuple[set[str], bool]:
        """Sync objects under one prefix of a bucket ("" for all of it), with pagination and incremental sync.

        Returns the record ids the listing keeps, and whether it covered every object.
        """
        if not self.data_source:
            raise ConnectionError("GCS connector is not initialized.")

        sync_filters = self.sync_filters if hasattr(self, 'sync_filters') and self.sync_filters else FilterCollection()

        extensions_filter = sync_filters.get(SyncFilterKey.FILE_EXTENSIONS)
        if extensions_filter and not extensions_filter.is_empty():
            self.logger.debug(
                f"File extensions filter active for bucket {bucket_name}: "
                f"operator={extensions_filter.operator_value}, extensions={extensions_filter.value}"
            )

        user_date_filters = self._get_date_filters()
        modified_after_ms, modified_before_ms, created_after_ms, created_before_ms = user_date_filters

        # Each listed prefix keeps its own page token and last sync time.
        sync_point_key = generate_record_sync_point_key(
            RecordType.FILE.value, "bucket", f"{bucket_name}/{prefix}" if prefix else bucket_name
        )
        sync_point = await self.record_sync_point.read_sync_point(sync_point_key)
        page_token = sync_point.get("page_token") if sync_point else None
        last_sync_time = sync_point.get("last_sync_time") if sync_point else None
        # A run resumed from a saved token never sees the pages before it.
        resumed = page_token is not None
        listing_started_at = sync_point.get("listing_started_at") if resumed else get_epoch_timestamp_in_ms()

        if last_sync_time:
            user_modified_after_ms = modified_after_ms
            if user_modified_after_ms:
                modified_after_ms = max(user_modified_after_ms, last_sync_time)
            else:
                modified_after_ms = last_sync_time

        batch_records = []
        self._moved_record_ids = {}
        # Only this bucket's: other buckets may be listed at the same time.
        self._legacy_markers_found = {i for i in self._legacy_markers_found if not i.startswith(f"{bucket_name}/")}
        self._failed_legacy_ids = {i for i in self._failed_legacy_ids if not i.startswith(f"{bucket_name}/")}
        self._listed_marker_ids = {i for i in self._listed_marker_ids if not i.startswith(f"{bucket_name}/")}
        self._parents_checked = {i for i in self._parents_checked if not i.startswith(f"{bucket_name}/")}
        self._seen_marker_folders = {i for i in self._seen_marker_folders if not i.startswith(f"{bucket_name}/")}
        self._parked_marker_folders = {i for i in self._parked_marker_folders if not i.startswith(f"{bucket_name}/")}
        self._listing_prefixes[bucket_name] = prefix
        self._resumed_buckets.discard(bucket_name)
        # Objects whose folder waits for a marker the listing has yet to reach: processed at its end.
        parked: list[tuple[dict, list[str], str, int | None]] = []
        if resumed:
            self._resumed_buckets.add(bucket_name)
        has_more = True
        listing_failed = False
        failed = FailedItems()
        max_timestamp = last_sync_time if last_sync_time else 0
        listed: set[str] = set()
        unjudged = False

        while has_more:
            try:
                async with self.rate_limiter:
                    response = await self.data_source.list_blobs(
                        bucket_name=bucket_name,
                        max_results=self.batch_size,
                        page_token=page_token,
                        prefix=prefix or None,
                    )

                    if not response.success:
                        code = _gcs_error_code(response)
                        self._prefix_problems.setdefault((bucket_name, prefix), (_problem_reason(code), code))
                        listing_failed = True
                        has_more = False
                        continue

                    objects_data = response.data
                    if not objects_data or "Contents" not in objects_data:
                        self.logger.debug(f"No objects found in bucket {bucket_name}")
                        has_more = False
                        continue

                    objects = objects_data["Contents"]
                    self.logger.debug(
                        f"Processing {len(objects)} objects from bucket {bucket_name}"
                    )

                    for obj in objects:
                        obj_ts = cutoff_ts = None
                        legacy_id = ""
                        judged = own_processing = False
                        try:
                            key = obj.get("Key", "")

                            is_folder = key.endswith("/")

                            if not (scope.includes_folder(key) if is_folder else scope.includes_file(key)):
                                if not is_folder:
                                    self.progress.note_filtered("folder")
                                continue

                            if not is_folder and not extension_passes_filter(sync_filters, get_file_extension(key)):
                                self.logger.debug(f"Skipping {key}: excluded by the file extensions filter")
                                self.progress.note_filtered("extension")
                                continue

                            if not self._pass_date_filters(obj, *user_date_filters):
                                self.progress.note_filtered("date")
                                continue

                            folder_id = f"{bucket_name}/{marker_folder_path(key)}" if is_folder else ""
                            # Listed already: most likely the file "d" beside the marker "d/", which may share no ID.
                            beside_file = folder_id in listed
                            # Kept before processing: an object that fails to process still exists.
                            listed |= listed_record_ids(bucket_name, key)
                            judged = True
                            if is_folder:
                                self._seen_marker_folders.add(folder_id)
                            if is_folder and legacy_marker_id(bucket_name, key) in recorded:
                                # Its raw key's ID: a record of this marker from before it was the folder
                                # its key stands for, or the folder an empty segment implies ("d//x").
                                legacy_id = legacy_marker_id(bucket_name, key)

                            if last_sync_time and not self._pass_date_filters(
                                obj, modified_after_ms, modified_before_ms, created_after_ms, created_before_ms
                            ):
                                if not is_folder and f"{bucket_name}/{key.lstrip('/')}" not in recorded:
                                    # Its content may be held by another key's record; decided once every prefix is listed.
                                    unrecorded.append(obj)
                                continue

                            # Track max timestamp for incremental sync (updated time)
                            last_modified = obj.get("LastModified")
                            if last_modified:
                                obj_ts = _gcs_datetime_to_epoch_ms(last_modified)
                                if obj_ts is not None:
                                    max_timestamp = max(max_timestamp, obj_ts)

                            cutoff_ts = None if is_folder else obj_ts

                            # Ensure folder hierarchy exists from file path (GCS has no real folder objects)
                            if is_folder:
                                path_segments = folders_above(marker_folder_path(key))
                            else:
                                path_segments = get_folder_path_segments_from_key(key)
                            if path_segments:
                                moved = self._moved_record_ids
                                folder_ids = {f"{bucket_name}/{s}" for s in path_segments}
                                if any(
                                    queued.id in moved and {moved[queued.id], queued.external_record_id} & folder_ids
                                    for queued, _ in batch_records
                                ):
                                    # A queued move leaves or takes one of these folders' IDs ("d/" leaving
                                    # "bucket/d/" for "bucket/d", which "d//" or "d//x" needs): saved first, so
                                    # a folder neither takes the record moving away nor stands where it goes.
                                    await self._process_records_with_retry(batch_records)
                                    batch_records = []
                                await self._ensure_parent_folders_exist(bucket_name, path_segments, key)

                            own_id = folder_id or f"{bucket_name}/{key.lstrip('/')}"
                            if (is_folder or own_id in self._listed_marker_ids) and any(
                                queued.external_record_id == own_id for queued, _ in batch_records
                            ):
                                # The file "d" is queued and this is its marker "d/", or the other way round:
                                # saved first, so the lookup by ID finds it.
                                await self._process_records_with_retry(batch_records)
                                batch_records = []

                            own_processing = True
                            record, permissions = await self._process_gcs_object(
                                obj, bucket_name
                            )
                            own_processing = False
                            if record:
                                if legacy_id in self._legacy_markers_found:
                                    # This marker's own record: a converted one is no longer under the ID;
                                    # one the move leaves where it is (in the trash) stays.
                                    listed.add(legacy_id)
                                if is_folder and record.external_record_id == legacy_marker_id(bucket_name, key):
                                    # Kept at its raw key beside a file's record. That one stays only while
                                    # its file is listed: the marker does not stand for it.
                                    listed.add(record.external_record_id)
                                    if not beside_file:
                                        listed.discard(folder_id)
                                batch_records.append((record, permissions))

                                if len(batch_records) >= self.batch_size:
                                    await self._process_records_with_retry(batch_records)
                                    batch_records = []
                            elif key.lstrip("/"):
                                # The processor returns no record for a real key only on an error.
                                failed.add(cutoff_ts)
                                self._keep_stored_record(recorded, bucket_name, key)
                                if legacy_id:
                                    # It may be this marker's record, not yet converted.
                                    listed.add(legacy_id)
                                    self._failed_legacy_ids.add(legacy_id)
                        except AwaitsItsMarker:
                            parked.append((obj, path_segments, legacy_id, cutoff_ts))
                            if key.endswith("/"):
                                self._parked_marker_folders.add(f"{bucket_name}/{marker_folder_path(key)}")
                            continue
                        except Exception as e:
                            log_skipped_part(
                                self.logger, e, f"Error processing object {obj.get('Key', 'unknown')}: {e}",
                            )
                            failed.add(cutoff_ts)
                            # An object that errored before it was judged may still be kept.
                            unjudged = unjudged or not judged
                            if legacy_id:
                                listed.add(legacy_id)
                                self._failed_legacy_ids.add(legacy_id)
                            if own_processing:
                                self._keep_stored_record(recorded, bucket_name, obj.get("Key", ""))
                            else:
                                # A folder or batch write failed: other stored records may be unwritten.
                                self._sync_incomplete = True
                            continue

                    has_more = objects_data.get("IsTruncated", False)
                    page_token = objects_data.get("NextContinuationToken")

                    if page_token and not failed.count and not parked:
                        # A saved token marks the pages before it done: their records, and a marker's
                        # move among them, are written first, so a resumed run does not skip them.
                        # After a failed object it stays before it, so an interrupted run retries it.
                        if batch_records:
                            await self._process_records_with_retry(batch_records)
                            batch_records = []
                        await self.record_sync_point.update_sync_point(
                            sync_point_key, {"page_token": page_token, "listing_started_at": listing_started_at}
                        )

            except Exception as e:
                log_failure(
                    self.logger, "connector.bucket_list_failed", e, level=skipped_part_level(e), include_error_text=False,
                    connector_id=self.connector_id, bucket=bucket_name,
                )
                self._prefix_problems.setdefault((bucket_name, prefix), ("not_listed", type(e).__name__))
                listing_failed = True
                has_more = False

        if parked:
            if listing_failed:
                # Not every key was listed: the folder's marker may still be on a page not read.
                for _obj, _segments, legacy_id, cutoff_ts in parked:
                    failed.add(cutoff_ts)
                    if legacy_id:
                        listed.add(legacy_id)
                        self._failed_legacy_ids.add(legacy_id)
            else:
                if batch_records:
                    # Saved first: a marker's move to a folder's ID lands before the folder is written.
                    try:
                        await self._process_records_with_retry(batch_records)
                    except Exception:
                        await self._clear_resume_token(sync_point_key, bucket_name)
                        raise
                    batch_records = []
                try:
                    batch_records = await self._process_parked(bucket_name, parked, failed, listed, recorded)
                except Exception:
                    await self._clear_resume_token(sync_point_key, bucket_name)
                    raise

        if batch_records:
            try:
                await self._process_records_with_retry(batch_records)
            except Exception:
                # The unsaved records sit on pages a resume token would skip, so
                # clear it and let the error fail the sync; no checkpoint is written.
                try:
                    await self.record_sync_point.update_sync_point(sync_point_key, {"page_token": None})
                except Exception as clear_error:
                    log_skipped_part(
                        self.logger, clear_error, f"Failed to clear the resume token for bucket {bucket_name}: {clear_error}"
                    )
                raise

        # Objects are listed by name, not time, so a checkpoint after a partial
        # listing would skip the older objects it never reached. The saved
        # page_token lets the next run resume.
        if failed.count:
            self.logger.warning(
                f"{failed.count} objects in bucket {bucket_name} failed to process; "
                "the next sync retries them"
            )
            # A saved resume token would skip the pages holding the failures.
            await self.record_sync_point.update_sync_point(sync_point_key, {"page_token": None})
        if listing_failed:
            return listed, False
        checkpoint = listing_checkpoint(failed.checkpoint(max_timestamp), listing_started_at)
        # The listing reached its end, so the saved token is spent even when no time was seen.
        done: dict[str, Any] = {"page_token": None, "listing_started_at": None}
        if checkpoint and checkpoint > 0:
            done["last_sync_time"] = checkpoint
        await self.record_sync_point.update_sync_point(sync_point_key, done)

        return listed, not (resumed or unjudged)

    def _keep_stored_record(self, recorded: Mapping[str, str], bucket_name: str, key: str) -> None:
        """Keep the stored record of an object that failed to process, so the unlink after a
        full sync leaves it alone; an object never stored leaves nothing to keep."""
        # A marker's record is the folder its key stands for, or, not yet converted, its raw key's.
        stored_as = marker_folder_path(key) if key.endswith("/") else key.lstrip("/")
        lookups = [f"{bucket_name}/{stored_as}"]
        if key.endswith("/"):
            lookups.append(legacy_marker_id(bucket_name, key))
        record_ids = [record_id for record_id in map(recorded.get, dict.fromkeys(lookups)) if record_id]
        if record_ids:
            self.data_entities_processor.note_kept_records(self.connector_id, record_ids)

    async def _clear_resume_token(self, sync_point_key: str, bucket_name: str) -> None:
        """Drop the saved listing position, so the next run lists the bucket from the start."""
        try:
            await self.record_sync_point.update_sync_point(sync_point_key, {"page_token": None})
        except Exception as clear_error:
            log_skipped_part(
                self.logger, clear_error, f"Failed to clear the resume token for bucket {bucket_name}: {clear_error}"
            )

    async def _process_parked(
        self, bucket_name: str, parked: list[tuple[dict, list[str], str, int | None]], failed: FailedItems,
        listed: set[str], recorded: Mapping[str, str],
    ) -> list[tuple[Record, list[Permission]]]:
        """Process the objects whose folder waited for its marker, once the listing has listed every
        key: a marker it reached has moved its record there, and one it did not is gone. Fewer
        folders above first: a parked marker comes before what needs its folder ("/d//" before "//d///")."""
        records: list[tuple[Record, list[Permission]]] = []
        for obj, segments, legacy_id, cutoff_ts in sorted(parked, key=lambda item: len(item[1])):
            key = obj.get("Key", "")
            if key.endswith("/"):
                self._parked_marker_folders.discard(f"{bucket_name}/{marker_folder_path(key)}")
            moved = self._moved_record_ids
            folder_ids = {f"{bucket_name}/{s}" for s in segments}
            if any(queued.id in moved and {moved[queued.id], queued.external_record_id} & folder_ids for queued, _ in records):
                # As in the listing: a queued move to one of these folders' IDs is saved before they are written.
                await self._process_records_with_retry(records)
                records = []
            own_processing = False
            try:
                await self._ensure_parent_folders_exist(bucket_name, segments)
                own_processing = True
                record, permissions = await self._process_gcs_object(obj, bucket_name)
            except Exception as e:
                log_skipped_part(self.logger, e, f"Error processing object {key}: {e}")
                record, permissions = None, []
                if not own_processing:
                    self._sync_incomplete = True
            if record:
                if legacy_id in self._legacy_markers_found:
                    listed.add(legacy_id)
                if key.endswith("/") and record.external_record_id == legacy_marker_id(bucket_name, key):
                    # Kept at its raw key beside a file's record.
                    listed.add(record.external_record_id)
                records.append((record, permissions))
                if len(records) >= self.batch_size:
                    await self._process_records_with_retry(records)
                    records = []
                continue
            failed.add(cutoff_ts)
            self._keep_stored_record(recorded, bucket_name, key)
            if legacy_id:
                listed.add(legacy_id)
                self._failed_legacy_ids.add(legacy_id)
        return records

    async def _ensure_parent_folders_exist(
        self, bucket_name: str, path_segments: list[str], key: str | None = None
    ) -> None:
        """Ensure folder records exist for each path segment (root to leaf).

        GCS, like S3, represents folders implicitly via object keys.
        For each segment (e.g. 'a', 'a/b', 'a/b/c'), upsert a folder record and its edges.
        Always processes all segments so that edges are re-created after full sync.
        Process in order so parent exists before child.
        """
        if not path_segments:
            return

        timestamp_ms = get_epoch_timestamp_in_ms()

        for i, segment in enumerate(path_segments):
            external_id = f"{bucket_name}/{segment}"
            if external_id in self._failed_legacy_ids:
                # Upserted here, the folder would take over the record of a marker that failed to convert.
                raise RuntimeError(f"{external_id} still holds the record of a marker that failed to convert")
            if bucket_name in self._resumed_buckets and external_id.endswith("/"):
                # "bucket/d/" is also the raw key "d/" had: a resumed listing may not have moved its record yet.
                held = await self.data_entities_processor.get_record_by_external_id(self.connector_id, external_id)
                if (held is not None and held.mime_type == MimeTypes.FOLDER.value
                        and held.external_revision_id not in (None, "", folder_marker_revision(bucket_name, segment + "/"))
                        and await occupant_awaits_its_marker(
                            self.data_entities_processor, self.connector_id, bucket_name, held, self._listed_marker_ids,
                        )):
                    raise RuntimeError(f"{external_id} still holds the record of a marker this listing resumed past")
            if external_id not in self._listed_marker_ids and external_id not in self._parents_checked:
                # A marker record still under its raw key "segment/" (or "/segment/": the ID drops leading
                # slashes) moves here when the listing reaches its marker. Written first, the folder would
                # stand where it goes, and the move would leave that record behind. A listing from the
                # start that has passed every key the marker could have, without saving it, needs no
                # look: the marker is gone, and its record leaves with the keys not listed.
                resumed = bucket_name in self._resumed_buckets
                parked_marker = external_id in self._parked_marker_folders
                failed_marker = external_id in self._seen_marker_folders and not parked_marker
                may_follow = parked_marker or (key is not None and marker_may_follow(
                    self._listing_prefixes.get(bucket_name, ""), segment, key,
                ))
                if (resumed or failed_marker or may_follow) and await marker_record_yet_to_move_to(
                    self.data_entities_processor, self.connector_id, bucket_name, segment,
                ) is not None:
                    if resumed:
                        # The marker may be before the saved position. The failure clears the position,
                        # so the next run lists the bucket from the start.
                        raise RuntimeError(f"{external_id} waits for its marker, which this listing may have resumed past")
                    if failed_marker:
                        raise RuntimeError(f"{external_id} waits for its marker, which failed to move its record there")
                    # Processed once the listing has listed every key ("/d//" lists before "d/").
                    raise AwaitsItsMarker(external_id)
                self._parents_checked.add(external_id)

            # Root folder: first segment has no parent. Others: parent is previous segment.
            parent_external_id = (
                f"{bucket_name}/{path_segments[i - 1]}" if i > 0 else None
            )
            parent_record_type = RecordType.FILE if parent_external_id else None
            record_name = folder_record_name(segment)
            web_url = self._generate_web_url(bucket_name, segment + "/")

            folder_record = FileRecord(
                id=str(uuid.uuid4()),
                record_name=record_name,
                record_type=RecordType.FILE,
                record_group_type=RecordGroupType.BUCKET.value,
                external_record_group_id=bucket_name,
                external_record_id=external_id,
                external_revision_id=None,
                version=0,
                origin=OriginTypes.CONNECTOR.value,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                source_created_at=timestamp_ms,
                source_updated_at=timestamp_ms,
                weburl=web_url,
                signed_url=None,
                hide_weburl=True,
                is_internal=True,
                parent_external_record_id=parent_external_id,
                parent_record_type=parent_record_type,
                size_in_bytes=0,
                is_file=False,
                extension=None,
                path=segment,
                mime_type=MimeTypes.FOLDER.value,
                md5_hash=None,
                crc32_hash=None,
            )

            permissions = await self._create_gcs_permissions(bucket_name, segment + "/")
            await self._process_records_with_retry([(folder_record, permissions)])

    def _get_gcs_revision_id(self, obj: dict) -> str:
        """
        Determines a stable revision ID for a GCS object.

        It prioritizes the MD5 hash as a content fingerprint, which is stable
        across renames/copies. If not available, it falls back to the
        generation/metageneration numbers.

        Args:
            obj: GCS object metadata dictionary

        Returns:
            Revision ID string (Md5Hash, "generation:metageneration", or "")
        """
        md5_hash = obj.get("Md5Hash")
        if md5_hash:
            return md5_hash

        generation = obj.get("Generation")
        if generation:
            metageneration = obj.get("Metageneration")
            return f"{generation}:{metageneration}" if metageneration else str(generation)

        return ""

    async def _process_gcs_object(
        self, obj: dict, bucket_name: str
    ) -> tuple[FileRecord | None, list[Permission]]:
        """Process a single GCS object and convert it to a FileRecord.

        Logic mirrors S3:
        1. Extract path and revision fingerprint
        2. Try lookup by path (externalRecordId) - PRIMARY
           ├─ Found → Compare revisions
           │   ├─ Different → Content change → Update record
           │   └─ Same → Skip (no changes)
           └─ Not Found → Try lookup by revision (externalRevisionId) - FALLBACK
               ├─ Found, and its key is gone from the bucket → Move/rename detected
               │   ├─ Remove old parent relationship
               │   └─ Update record
               └─ Not Found, or its key is still listed (a copy) → New file → Create new record
        """
        try:
            key = obj.get("Key", "")
            if not key:
                return None, []

            is_folder = key.endswith("/")
            is_file = not is_folder

            normalized_key = key.lstrip("/")
            if not normalized_key:
                return None, []

            # Parse timestamps (updated ≈ LastModified; created from TimeCreated when present)
            last_modified = obj.get("LastModified")
            timestamp_ms = _gcs_datetime_to_epoch_ms(last_modified) or get_epoch_timestamp_in_ms()

            time_created = obj.get("TimeCreated")
            created_timestamp_ms = _gcs_datetime_to_epoch_ms(time_created) or timestamp_ms

            # A folder marker is the folder record its key stands for, which the
            # keys of the files below it imply too.
            folder_path = marker_folder_path(normalized_key) if is_folder else ""
            external_record_id = f"{bucket_name}/{folder_path or normalized_key}"

            # Use a stable "content fingerprint" first (similar to S3 ETag usage).
            # - `Md5Hash` changes when content changes and is stable across renames/copies when content is identical
            # - fall back to generation/metageneration when no md5 is available (e.g., composite objects)
            current_revision_id = (
                folder_marker_revision(bucket_name, normalized_key) if is_folder
                else self._get_gcs_revision_id(obj)
            )

            existing_record = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, external_record_id
            )
            if existing_record and self._moved_record_ids.get(existing_record.id) == external_record_id:
                # Already moving away from this ID in this batch (a legacy marker "d/" leaving
                # "bucket/d/" for "bucket/d"): not this object's record, which would share its id.
                existing_record = None
            beside_file = is_folder and holds_a_file(existing_record)
            if beside_file:
                # The file "d" and the marker "d/" are two objects: the file keeps its ID, and the
                # marker the raw key it was always stored under, until the file's record is gone.
                external_record_id = legacy_marker_id(bucket_name, normalized_key)
                existing_record = await self.data_entities_processor.get_record_by_external_id(
                    self.connector_id, external_record_id
                )
            if is_folder and external_record_id in self._failed_legacy_ids:
                # Its ID still holds the record of a marker that failed to convert this run ("d/" under
                # "bucket/d/" when this is "d//"): taking it over would hand that marker's record to this
                # folder. It waits for the next sync, by which that marker has moved to its folder's ID.
                self.logger.warning(f"Not syncing {normalized_key} yet: its folder ID still holds an unconverted marker")
                return None, []
            occupant = None
            if (is_folder and not beside_file and existing_record and is_folder_record(existing_record)
                    and existing_record.external_revision_id not in (None, "", current_revision_id)):
                # Another marker's record from before markers were their folders ("d/" still under
                # "bucket/d/" when this is "d//").
                if bucket_name in self._resumed_buckets and await occupant_awaits_its_marker(
                    self.data_entities_processor, self.connector_id, bucket_name, existing_record,
                    self._listed_marker_ids,
                ):
                    # That marker has not moved to its folder's ID yet and this listing resumed past it:
                    # moving this marker's record in would retire its only record. A listing from the
                    # start reaches that marker first, so one it did not reach is gone from the bucket.
                    self.logger.warning(f"Not syncing {normalized_key} yet: its folder ID still holds an unconverted marker")
                    return None, []
                occupant, existing_record = existing_record, None
            if existing_record is None and is_folder and not beside_file:
                # A marker stored under its raw key is moved to its folder's ID in place, so what
                # points at its record (a saved selection) still finds it. The move retires an occupant.
                legacy = await legacy_marker_record(
                    self.data_entities_processor, self.connector_id, bucket_name, normalized_key
                )
                # One the connector trashed is not moved: the processor skips a move of a record in the
                # trash, so no folder would be written. The marker gets a new folder record instead.
                if legacy and not in_connector_trash(legacy):
                    existing_record = legacy
                    self._legacy_markers_found.add(existing_record.external_record_id)
                    self._moved_record_ids[existing_record.id] = existing_record.external_record_id
            if occupant is not None and existing_record is None:
                # No record of this marker's own to move in: the one there stays its record. Deleting it
                # frees no ID (a save restores a trashed record at its ID) and detaches its children.
                existing_record = occupant
            if is_folder and not beside_file:
                self._listed_marker_ids.add(external_record_id)

            if existing_record:
                stored_revision = existing_record.external_revision_id or ""

                # Content changed or missing revision - sync properly from GCS
                if current_revision_id and stored_revision and current_revision_id != stored_revision:
                    self.logger.debug(
                        f"Content change detected: {normalized_key} - externalRevisionId changed from {stored_revision} to {current_revision_id}"
                    )
                elif not current_revision_id or not stored_revision:
                    if not current_revision_id:
                        self.logger.warning(
                            f"Current revision missing for {normalized_key}, processing record"
                        )
                    if not stored_revision:
                        self.logger.debug(
                            f"Stored revision missing for {normalized_key}, processing record"
                        )
            elif current_revision_id and is_file:
                # A folder is its key alone: no content to follow, and a marker's record id is
                # not its key, so a presence check of that id would not find the marker.
                existing_record = await file_record_by_revision(
                    self.data_entities_processor, self.connector_id, current_revision_id
                )
                if existing_record and (
                    existing_record.id in self._moved_record_ids or await self._still_in_bucket(existing_record)
                ):
                    self.logger.debug(
                        f"New document: {normalized_key} is a copy of {existing_record.external_record_id}, not a move"
                    )
                    existing_record = None

                if existing_record:
                    self._moved_record_ids[existing_record.id] = existing_record.external_record_id
                    self.logger.debug(
                        f"Move/rename detected: {normalized_key} - file moved from {existing_record.external_record_id} to {external_record_id}"
                    )
                else:
                    self.logger.debug(f"New document: {normalized_key}")
            else:
                self.logger.debug(f"New document: {normalized_key} (no revision available)")

            # Prepare record data: all items are RecordType.FILE; folders have is_file=False
            record_type = RecordType.FILE
            extension = get_file_extension(normalized_key) if is_file else None
            # A folder marker's own content type is not a folder mimeType.
            mime_type = (MimeTypes.FOLDER.value if is_folder
                         else obj.get("ContentType") or get_mimetype_for_gcs(normalized_key))

            if is_folder:
                parent_path = (folders_above(folder_path) or [None])[-1]
            else:
                parent_path = get_parent_path_from_key(normalized_key)
            parent_external_id = f"{bucket_name}/{parent_path}" if parent_path else None
            parent_record_type = RecordType.FILE if parent_path else None

            web_url = self._generate_web_url(bucket_name, normalized_key)

            record_id = existing_record.id if existing_record else str(uuid.uuid4())
            if is_folder:
                record_name = folder_record_name(folder_path)
            else:
                record_name = normalized_key.rstrip("/").split("/")[-1] or normalized_key.rstrip("/")


            version = 0 if not existing_record else existing_record.version + 1

            file_record = FileRecord(
                id=record_id,
                record_name=record_name,
                record_type=record_type,
                record_group_type=RecordGroupType.BUCKET.value,
                external_record_group_id=bucket_name,
                external_record_id=external_record_id,
                external_revision_id=current_revision_id,
                version=version,
                origin=OriginTypes.CONNECTOR.value,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                source_created_at=existing_record.source_created_at if existing_record else created_timestamp_ms,
                source_updated_at=timestamp_ms,
                weburl=web_url,
                signed_url=None,
                hide_weburl=True,
                is_internal=True if is_folder else False,
                parent_external_record_id=parent_external_id,
                parent_record_type=parent_record_type,
                size_in_bytes=obj.get("Size", 0) if is_file else 0,
                is_file=is_file,
                extension=extension,
                path=folder_path or normalized_key,
                mime_type=mime_type,
                md5_hash=obj.get("Md5Hash"),
                crc32_hash=obj.get("Crc32c"),
            )

            if (
                hasattr(self, 'indexing_filters')
                and self.indexing_filters
                and not self.indexing_filters.is_enabled(IndexingFilterKey.FILES, default=True)
            ):
                file_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            permissions = await self._create_gcs_permissions(bucket_name, key)

            return file_record, permissions

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error processing GCS object: {e}")
            return None, []

    async def _still_in_bucket(self, record: Record) -> bool:
        """Whether ``record``'s object is still listed. A check that fails counts as yes:
        taking a copy for a move would lose the original's record."""
        bucket_name = record.external_record_group_id
        key = path_in_container(bucket_name, record.external_record_id)
        if not bucket_name or not key:
            return True
        try:
            async with self.rate_limiter:
                response = await self.data_source.list_blobs(bucket_name=bucket_name, prefix=key, max_results=1)
        except Exception as e:
            self.logger.warning(f"Could not check whether {bucket_name}/{key} still exists: {e}")
            return True
        if not response.success:
            self.logger.warning(f"Could not check whether {bucket_name}/{key} still exists: {response.error}")
            return True
        # Names list in lexicographic order, so the key itself comes first among those it prefixes.
        contents = (response.data or {}).get("Contents") or []
        return bool(contents) and contents[0].get("Key") == key

    async def _create_gcs_permissions(
        self, bucket_name: str, key: str
    ) -> list[Permission]:
        """Objects inherit their parent folder or the bucket. No permission edges."""
        return []

    async def test_connection_and_access(self) -> bool:
        """Test connection and access: fails only when no bucket the sync uses can be read.

        Named buckets (the configured one, or the Bucket Names filter) are probed with a
        one-object listing, so the service account needs no permission to list the project's
        buckets. A named bucket it cannot read is reported and skipped while another is readable.
        """
        if not self.data_source:
            return False
        try:
            return await self._check_access()
        except Exception as e:
            if is_source_outage(e):
                raise
            # getattr: the test also runs on a connector that is not fully built.
            log_failure(
                self.logger, "connector.connection_test_failed", e, include_error_text=False,
                connector_id=getattr(self, "connector_id", None),
            )
            return False

    async def _check_access(self) -> bool:
        assert self.data_source is not None
        filters = getattr(self, "sync_filters", None)
        bucket_name = getattr(self, "bucket_name", None)
        named = [bucket_name] if bucket_name else included_names(filters if filters else FilterCollection(), "buckets")
        if named:
            return await self._probed_access([b for b in named if b])
        response = await self.data_source.list_buckets()
        if not response.success:
            code = _gcs_error_code(response)
            self._log_connection_failure(code)
            outage = _outage_error([code])
            if outage is not None:
                raise outage
            await self.notify(
                type=NotificationType.CONNECTOR_AUTH_ERROR,
                severity=NotificationSeverity.ERROR,
                title=self._notification_title("Failed to list buckets"),
                message=f"Failed to list buckets ({code}). Check the service account, or name the "
                "buckets in the Bucket Names filter so the account does not need to list them.",
            )
            return False
        # Only the buckets the sync will read, as the sync filters them.
        listed = [
            name for name in (b.get("name") for b in (response.data or {}).get("Buckets", []))
            if name and name_passes_filter(filters if filters else FilterCollection(), "buckets", name)
        ]
        return await self._probed_access(listed)

    async def _probed_access(self, buckets: list[str]) -> bool:
        """Probe every bucket; True if one is readable, with one notice naming every unreadable one.

        None readable: False and an error notice, or the outage itself when every failure was one.
        """
        codes = {b: await self._probe_bucket(b) for b in buckets}
        refused = {b: c for b, c in codes.items() if c}
        if refused and len(refused) == len(codes):
            self._log_connection_failure(next(iter(refused.values())))
            await self._notify_unreadable(refused, None)
            outage = _outage_error(list(refused.values()))
            if outage is not None:
                raise outage
            return False
        if refused:
            await self._notify_unreadable(refused, NotificationSeverity.WARNING)
        self.logger.info("GCS connection test successful.")
        return True

    async def _probe_bucket(self, bucket_name: str) -> str | None:
        """None if one object of the bucket (under a chosen folder, when folders are chosen) can be listed, else the error code."""
        assert self.data_source is not None
        filters = getattr(self, "sync_filters", None)
        prefixes = FolderScope.from_filters(filters if filters else FilterCollection()).list_prefixes
        first_error: str | None = None
        # An account may be allowed only under the chosen folders, so the bucket is readable if any of them lists.
        for prefix in prefixes:
            response = await self.data_source.list_blobs(bucket_name=bucket_name, prefix=prefix or None, max_results=1)
            if response.success:
                return None
            first_error = first_error or _gcs_error_code(response)
        return first_error

    def _log_connection_failure(self, code: str) -> None:
        log_event(
            self.logger, "connector.connection_test_failed", level=logging.ERROR,
            connector_id=self.connector_id, error_code=code,
        )

    async def _notify_unreadable(self, found: dict[str, str], severity: NotificationSeverity | None) -> None:
        """One notice for the buckets the check could not read, each with its error code.

        The hint follows the cause: a permission hint for a refusal, a name check for a missing
        bucket, and only "try again" for a failed listing (a 503 is not a permission problem).
        """
        for bucket, code in sorted(found.items()):
            log_event(
                self.logger, "connector.bucket_skipped", level=logging.WARNING,
                connector_id=self.connector_id, bucket=bucket, reason=_problem_reason(code), error_code=code,
            )
        reasons = {_problem_reason(c) for c in found.values()}
        hints = []
        if "not_found" in reasons:
            missing = sorted(b for b, c in found.items() if c == _NOT_FOUND)
            hints.append(f"Check the name of the missing one(s) ({', '.join(missing)}).")
        if "access_denied" in reasons:
            hints.extend(_access_hints(set(found.values()), "the refused ones"))
        if "not_listed" in reasons:
            hints.append("A bucket that could not be listed may be a temporary Google error; try again.")
        what = "read" if reasons != {"not_listed"} else "list"
        await self.notify(
            type=NotificationType.CONNECTOR_AUTH_ERROR if reasons & {"access_denied", "not_found"} else NotificationType.CONNECTOR_SYNC_ERROR,
            severity=severity or NotificationSeverity.ERROR,
            title=self._notification_title(f"Some buckets cannot be {what}"),
            message=f"{'Skipped, the' if severity else 'The'} service account cannot {what}: {_named(found)}. {' '.join(hints)}",
        )

    async def get_signed_url(self, record: Record) -> str | None:
        """Generate a signed URL for a GCS object."""
        if not self.data_source:
            raise connector_not_ready(self.display_name)
        try:
            bucket_name = record.external_record_group_id
            if not bucket_name:
                self.logger.warning(f"No bucket name found for record: {record.id}")
                return None

            external_record_id = record.external_record_id
            if not external_record_id:
                self.logger.warning(f"No external_record_id found for record: {record.id}")
                return None

            if external_record_id.startswith(f"{bucket_name}/"):
                key = external_record_id[len(f"{bucket_name}/"):]
            else:
                key = external_record_id.lstrip("/")

            key = unquote(key)

            self.logger.debug(
                f"Generating signed URL - Bucket: {bucket_name}, "
                f"Key: {key}, Record ID: {record.id}"
            )

            response = await self.data_source.generate_signed_url(
                bucket_name=bucket_name,
                blob_name=key,
                expiration=_SIGNED_URL_LIFETIME_SECONDS,
            )

            if response.success and response.data:
                return response.data.get("url")

            error_msg = response.error or "Unknown error"
            # The status comes off the google.api_core exception. The error text
            # embeds the bucket and object key, so matching phrases in it would
            # let a key like "hr/permissions/2024.xlsx" pick the status.
            source_status = getattr(response, "status_code", None)
            self.logger.error(
                f"❌ FAILED: Failed to generate signed URL (status {source_status}). "
                f"Error: {error_msg} | Bucket: {bucket_name} | Key: {key} | Record ID: {record.id}"
            )
            raise map_source_status(source_status, connector=self.display_name)
        except HTTPException:
            raise
        except Exception as e:
            self.logger.error(
                f"Error generating signed URL for record {record.id}: {e}", exc_info=True
            )
            raise to_stream_error(e, connector=self.display_name) from e

    async def stream_record(self, record: Record) -> StreamingResponse:
        """Stream GCS object content."""
        if isinstance(record, FileRecord) and not record.is_file:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="Cannot stream folder content",
            )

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
            mime_type=record.mime_type if record.mime_type else "application/octet-stream",
            fallback_filename=f"record_{record.id}"
        )

    async def cleanup(self) -> None:
        """Clean up resources used by the connector."""
        self.logger.info("Cleaning up GCS connector resources.")
        self.data_source = None

    async def get_filter_options(
        self,
        filter_key: str,
        page: int = 1,
        limit: int = 20,
        search: str | None = None,
        cursor: str | None = None
    ) -> FilterOptionsResponse:
        """Get dynamic filter options for filters."""
        if filter_key == "buckets":
            return await self._get_bucket_options(page, limit, search)
        else:
            raise ValueError(f"Unsupported filter key: {filter_key}")

    async def _get_bucket_options(
        self,
        page: int,
        limit: int,
        search: str | None
    ) -> FilterOptionsResponse:
        """Get list of available buckets."""
        if not self.data_source:
            return FilterOptionsResponse(
                success=False,
                options=[],
                page=page,
                limit=limit,
                has_more=False,
                message="GCS connector is not initialized"
            )

        response = await self.data_source.list_buckets()
        if not response.success:
            # The route answers it without the text: the data source's error carries Google's request URL and project id.
            raise RuntimeError(f"Failed to list buckets: {response.error}")

        buckets_data = response.data
        if not buckets_data or "Buckets" not in buckets_data:
            return FilterOptionsResponse(
                success=True,
                options=[],
                page=page,
                limit=limit,
                has_more=False
            )

        all_buckets = [
            bucket.get("name") for bucket in buckets_data["Buckets"]
            if bucket.get("name")
        ]

        if search:
            search_lower = search.lower()
            all_buckets = [
                bucket for bucket in all_buckets
                if search_lower in bucket.lower()
            ]

        start_idx = (page - 1) * limit
        end_idx = start_idx + limit
        paginated_buckets = all_buckets[start_idx:end_idx]
        has_more = end_idx < len(all_buckets)

        options = [
            FilterOption(id=bucket, label=bucket)
            for bucket in paginated_buckets
        ]

        return FilterOptionsResponse(
            success=True,
            options=options,
            page=page,
            limit=limit,
            has_more=has_more
        )

    def handle_webhook_notification(self, notification: dict) -> None:
        """Handle webhook notifications from the source."""
        raise NotImplementedError("This method is not supported")

    async def reindex_records(self, record_results: list[Record]) -> None:
        """Reindex records by checking for updates at source and publishing reindex events."""
        try:
            if not record_results:
                self.logger.debug("No records to reindex")
                return

            self.logger.debug(f"Starting reindex for {len(record_results)} GCS records")

            if not self.data_source:
                self.logger.error("GCS connector is not initialized.")
                raise Exception("GCS connector is not initialized.")

            org_id = self.data_entities_processor.org_id
            updated_records = []
            non_updated_records = []

            for record in record_results:
                if (isinstance(record, FileRecord) and not record.is_file) or (
                    isinstance(record.external_record_id, str) and record.external_record_id.endswith("/")
                ):
                    # A folder has no content to refresh, and its id read as a key names another
                    # object: a file of the marker's name for "a", the marker of the folder above
                    # for the folder an empty key segment implies ("a/" for "a//b").
                    continue
                try:
                    updated_record_data = await self._check_and_fetch_updated_record(
                        org_id, record
                    )
                    if updated_record_data:
                        updated_record, permissions = updated_record_data
                        updated_records.append((updated_record, permissions))
                    else:
                        non_updated_records.append(record)
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
                    continue

            if updated_records:
                await self.data_entities_processor.on_new_records(updated_records)
                self.logger.debug(f"Updated {len(updated_records)} records in DB")

            if non_updated_records:
                await self.data_entities_processor.reindex_existing_records(non_updated_records)
                self.logger.debug(f"Published reindex events for {len(non_updated_records)} records")

        except Exception as e:
            self.logger.error(f"Error during GCS reindex: {e}", exc_info=True)
            raise

    async def _check_and_fetch_updated_record(
        self, org_id: str, record: Record
    ) -> tuple[Record, list[Permission]] | None:
        """Check if record has been updated at source and fetch updated data."""
        try:
            bucket_name = record.external_record_group_id
            external_record_id = record.external_record_id

            if not bucket_name or not external_record_id:
                self.logger.warning(f"Missing bucket or external_record_id for record {record.id}")
                return None

            if external_record_id.startswith(f"{bucket_name}/"):
                normalized_key = external_record_id[len(f"{bucket_name}/"):]
            else:
                normalized_key = external_record_id.lstrip("/")

            if not normalized_key:
                self.logger.warning(f"Invalid key for record {record.id}")
                return None

            response = await self.data_source.head_blob(
                bucket_name=bucket_name,
                blob_name=normalized_key
            )

            if not response.success:
                self.logger.warning(f"Object {normalized_key} not found in bucket {bucket_name}")
                return None

            obj_metadata = response.data
            if not obj_metadata:
                return None

            # Check revision ID
            current_revision_id = self._get_gcs_revision_id(obj_metadata)
            stored_revision = record.external_revision_id

            if current_revision_id and stored_revision and current_revision_id == stored_revision:
                self.logger.debug(f"Record {record.id}: external_revision_id unchanged ({current_revision_id})")
                return None

            if current_revision_id and stored_revision and current_revision_id != stored_revision:
                self.logger.debug(
                    f"Record {record.id}: external_revision_id changed from {stored_revision} to {current_revision_id}"
                )
            else:
                if not current_revision_id:
                    self.logger.warning(
                        f"Record {record.id}: current revision missing for {normalized_key}, processing record"
                    )
                if not stored_revision:
                    self.logger.debug(
                        f"Record {record.id}: stored revision missing for {normalized_key}, processing record"
                    )

            # Parse timestamps
            last_modified = obj_metadata.get("LastModified")
            timestamp_ms = _gcs_datetime_to_epoch_ms(last_modified) or get_epoch_timestamp_in_ms()
            time_created = obj_metadata.get("TimeCreated")
            created_ms = _gcs_datetime_to_epoch_ms(time_created)
            resolved_source_created = (
                record.source_created_at
                if record.source_created_at is not None
                else (created_ms if created_ms is not None else timestamp_ms)
            )

            is_folder = normalized_key.endswith("/")
            is_file = not is_folder

            extension = get_file_extension(normalized_key) if is_file else None
            # A folder marker's own content type is not a folder mimeType.
            mime_type = (MimeTypes.FOLDER.value if is_folder
                         else obj_metadata.get("ContentType") or get_mimetype_for_gcs(normalized_key))

            parent_path = get_parent_path_from_key(normalized_key)
            parent_external_id = f"{bucket_name}/{parent_path}" if parent_path else None
            parent_record_type = RecordType.FILE if parent_path else None

            web_url = self._generate_web_url(bucket_name, normalized_key)


            record_name = normalized_key.rstrip("/").split("/")[-1] or normalized_key.rstrip("/")

            updated_external_record_id = f"{bucket_name}/{normalized_key}"

            # All items are RecordType.FILE; folders have is_file=False
            updated_record = FileRecord(
                id=record.id,
                record_name=record_name,
                record_type=RecordType.FILE,
                record_group_type=RecordGroupType.BUCKET.value,
                external_record_group_id=bucket_name,
                external_record_id=updated_external_record_id,
                external_revision_id=current_revision_id,
                version=record.version + 1,
                origin=OriginTypes.CONNECTOR.value,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                source_created_at=resolved_source_created,
                source_updated_at=timestamp_ms,
                weburl=web_url,
                signed_url=None,
                hide_weburl=True,
                is_internal=True if is_folder else False,
                parent_external_record_id=parent_external_id,
                parent_record_type=parent_record_type,
                size_in_bytes=obj_metadata.get("ContentLength", 0) if is_file else 0,
                is_file=is_file,
                extension=extension,
                path=normalized_key,
                mime_type=mime_type,
                md5_hash=obj_metadata.get("Md5Hash"),
                crc32_hash=obj_metadata.get("Crc32c"),
            )

            if (
                hasattr(self, 'indexing_filters')
                and self.indexing_filters
                and not self.indexing_filters.is_enabled(IndexingFilterKey.FILES, default=True)
            ):
                updated_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            permissions = await self._create_gcs_permissions(bucket_name, normalized_key)

            return updated_record, permissions

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
            return None

    async def run_incremental_sync(self) -> None:
        """Run an incremental synchronization from buckets."""
        self.logger.info("Starting GCS incremental sync.")

        if not self.data_source:
            raise ConnectionError("GCS connector is not initialized.")

        self._bucket_problems = {}
        self._folder_problems = {}
        self._prefix_problems = {}
        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service, self.filter_key, self.connector_id, self.logger
        )

        sync_filters = self.sync_filters if hasattr(self, 'sync_filters') and self.sync_filters else FilterCollection()

        selected_buckets = included_names(sync_filters, "buckets")
        if not self.bucket_name:
            await remove_deselected_containers(
                self.data_entities_processor, self.config_service, self.connector_id, "buckets", sync_filters, self.logger
            )

        buckets_to_sync = []
        if self.bucket_name:
            buckets_to_sync = [self.bucket_name]
            self.logger.info(f"Using configured bucket: {self.bucket_name}")
        elif selected_buckets:
            buckets_to_sync = selected_buckets
            self.logger.info(f"Using filtered buckets: {buckets_to_sync}")
        else:
            buckets_response = await self.data_source.list_buckets()
            if not buckets_response.success:
                await self._fail_listing_buckets(buckets_response)
            if buckets_response.data:
                buckets_data = buckets_response.data
                if "Buckets" in buckets_data:
                    buckets_to_sync = [
                        bucket.get("name") for bucket in buckets_data["Buckets"]
                        if name_passes_filter(sync_filters, "buckets", bucket.get("name"))
                    ]

        if not buckets_to_sync:
            self.logger.warning("No buckets to sync")
            return

        self.progress.set_units("bucket", 0, sum(1 for b in buckets_to_sync if b))
        for bucket_name in buckets_to_sync:
            if not bucket_name:
                continue
            try:
                self.logger.debug(f"Incremental sync for bucket: {bucket_name}")
                await self._sync_bucket(bucket_name)
            except Exception as e:
                log_skipped_failure(
                    self.logger, "connector.bucket_sync_failed", e, include_error_text=False,
                    connector_id=self.connector_id, bucket=bucket_name,
                )
                self._bucket_problems.setdefault(bucket_name, ("sync_failed", type(e).__name__))
                continue
            finally:
                self.progress.advance_units("bucket")

        await self._report_bucket_problems([b for b in buckets_to_sync if b])
        self.logger.info("GCS incremental sync completed.")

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
        **kwargs: object,
    ) -> "GCSConnector":
        """Factory method to create and initialize connector."""
        org_id = kwargs.pop("org_id", None)
        data_entities_processor = GCSDataSourceEntitiesProcessor(
            logger, data_store_provider, config_service
        )
        await data_entities_processor.initialize(org_id=org_id)

        return cls(
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by,
        )

