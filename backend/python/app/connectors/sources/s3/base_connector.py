"""
Base connector for S3-compatible storage systems (AWS S3, MinIO, etc.)

This module provides shared functionality for connectors that work with S3-compatible
object storage systems. The base classes and utilities here are used by both
S3Connector and MinIOConnector to avoid code duplication.
"""

import asyncio
import logging
import mimetypes
import re
import uuid
from abc import abstractmethod
from collections.abc import Callable, Container
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import datetime, timezone
from logging import Logger
from typing import Any
from urllib.parse import quote

from aiobotocore.config import AioConfig
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.address_policy import public_only_for_scope
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    ConnectorInitError,
    IncompleteSyncError,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.data_store import DataStoreProvider
from app.connectors.core.base.error.stream_errors import (
    connector_not_ready,
    map_source_status,
    not_downloadable,
    not_found_at_source,
    to_stream_error,
)
from app.connectors.core.base.sync_point.sync_point import (
    FailedItems,
    SyncDataPointType,
    SyncPoint,
    generate_record_sync_point_key,
    listing_checkpoint,
)
from app.connectors.core.interfaces.connector.apps import App
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterOption,
    FilterOptionsResponse,
    IndexingFilterKey,
    SyncFilterKey,
    extension_passes_filter,
    included_names,
    load_connector_filters,
    name_passes_filter,
)
from app.connectors.core.registry.folder_scope import (
    AwaitsItsMarker,
    FolderScope,
    clean_up_scope,
    file_record_by_revision,
    folder_marker_revision,
    folder_record_name,
    folders_above,
    holds_a_file,
    is_folder_record,
    legacy_marker_id,
    legacy_marker_record,
    listed_record_ids,
    marker_folder_path,
    marker_may_follow,
    marker_record_yet_to_move_to,
    moves_not_yet_saved,
    occupant_awaits_its_marker,
    path_in_container,
    recorded_ids,
    remove_container,
    remove_deselected_containers,
    remove_records_not_listed,
    with_leading_slash_prefixes,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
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
from app.services.graph_db.common.record_visibility import in_connector_trash
from app.services.notification.types import (
    NotificationSeverity,
    NotificationType,
)
from app.sources.client.s3.s3 import S3Response
from app.utils.error_class import (
    log_failure,
    log_skipped_failure,
    log_skipped_part,
    skipped_part_level,
)
from app.utils.logging_fields import log_event
from app.utils.streaming import create_stream_record_response, stream_content
from app.utils.time_conversion import datetime_to_epoch_ms, get_epoch_timestamp_in_ms


def _bucket_creation_dates_from_list_buckets(
    api_buckets: list[dict] | None, target_names: set[str]
) -> dict[str, int]:
    """Map bucket name -> creation time (epoch ms) from ListBuckets response.

    AWS S3 and S3-compatible APIs include CreationDate per bucket. Names not in
    target_names or without a parseable date are omitted.
    """
    out: dict[str, int] = {}
    if not api_buckets or not target_names:
        return out
    for b in api_buckets:
        name = b.get("Name")
        if not name or name not in target_names:
            continue
        cd = b.get("CreationDate")
        ts = datetime_to_epoch_ms(cd) if cd else None
        if ts is not None:
            out[name] = ts
    return out

# Default connector endpoint for signed URL generation
DEFAULT_CONNECTOR_ENDPOINT = "http://localhost:8000"
# The only caller fetches the URL at once on the server; S3 checks expiry when the GET starts.
PRESIGNED_URL_EXPIRY_SECONDS = 300


def _s3_last_modified_to_epoch_ms(last_modified: Any) -> int:
    """Map S3 LastModified (datetime or ISO string from some S3-compatible APIs) to epoch ms."""
    parsed = datetime_to_epoch_ms(last_modified)
    if parsed is not None:
        return parsed
    return get_epoch_timestamp_in_ms()


def get_file_extension(key: str) -> str | None:
    """Extracts the extension from an S3 key."""
    if "." in key:
        parts = key.split(".")
        if len(parts) > 1:
            return parts[-1].lower()
    return None


def get_parent_path_from_key(key: str) -> str | None:
    """Extracts the parent path from an S3 key (without leading slash).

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
    """Derives folder path segments from an S3 key for hierarchy creation.

    S3 list_objects only returns object keys (files); there are no separate folder objects.
    For each file key (e.g. a/b/c/file.txt), returns the folder path segments that must exist:
    e.g. ['a', 'a/b', 'a/b/c']. For a root-level key (e.g. file.txt) returns [].

    Args:
        key: S3 object key (may have leading/trailing slashes)

    Returns:
        List of cumulative path segments (folders only), root to leaf, no duplicates.
    """
    if not key:
        return []
    normalized = key.lstrip("/").rstrip("/")
    if not normalized or "/" not in normalized:
        return []
    parts = normalized.split("/")
    # Last part is the file (or folder key); segments are the folder path prefix
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def get_parent_weburl_for_s3(parent_external_id: str, base_console_url: str = "https://s3.console.aws.amazon.com") -> str:
    """Generate webUrl for an S3/MinIO directory based on parent external_id.

    Args:
        parent_external_id: External ID in format "bucket_name/path" or just "bucket_name"
        base_console_url: Base URL for the console (different for S3 vs MinIO)

    Returns:
        Console URL for the directory
    """
    if "/" in parent_external_id:
        parts = parent_external_id.split("/", 1)
        bucket_name = parts[0]
        path = parts[1]
        path = path.lstrip("/")
        if path and not path.endswith("/"):
            path = path + "/"
        return f"{base_console_url}/s3/object/{bucket_name}?prefix={quote(path, safe='/')}"
    else:
        bucket_name = parent_external_id
        return f"{base_console_url}/s3/buckets/{bucket_name}"


def get_parent_path_for_s3(parent_external_id: str) -> str | None:
    """Extract directory path from S3 parent external_id.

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


def parse_parent_external_id(parent_external_id: str) -> tuple[str, str | None]:
    """Parse parent_external_id to extract bucket_name and normalized path.

    This helper method extracts the common parsing logic for parent_external_id
    used by both S3 and MinIO connectors to generate parent web URLs.

    Args:
        parent_external_id: External ID in format "bucket_name/path" or just "bucket_name"

    Returns:
        A tuple of (bucket_name, normalized_path) where normalized_path is None
        if parent_external_id contains only a bucket name, otherwise it's the
        path normalized (leading slashes removed, trailing slash added if not present).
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


def make_s3_composite_revision(bucket_name: str, normalized_key: str, raw_etag: str | None) -> str:
    """Build external_revision_id for S3. Uses bucket/etag so move/rename can be detected
    (same etag in same bucket). When etag is missing, falls back to bucket/key for uniqueness."""
    if raw_etag:
        return f"{bucket_name}/{raw_etag}"
    return f"{bucket_name}/{normalized_key}|"


def get_mimetype_for_s3(key: str, *, is_folder: bool = False) -> str:
    """Determines the correct MimeTypes string value for an S3 object."""
    if is_folder:
        return MimeTypes.FOLDER.value

    mime_type_str, _ = mimetypes.guess_type(key)
    if mime_type_str:
        try:
            return MimeTypes(mime_type_str).value
        except ValueError:
            return MimeTypes.BIN.value
    return MimeTypes.BIN.value


def _error_code(error: object) -> str:
    """The short code of a store error ("AccessDenied", "NoSuchBucket"), never its message, which can name hosts or keys."""
    match = re.match(r"[A-Za-z][A-Za-z0-9_.]{0,63}(?=:|$)", str(error or "").strip())
    return match.group(0) if match else "Error"


_STATUS_CODES = {403: "AccessDenied", 404: "NoSuchBucket"}
_NOT_FOUND_CODES = {"NoSuchBucket", "NotFound"}


# A bare 404 to a request for one object means that object, not its bucket.
_OBJECT_STATUS_CODES = {**_STATUS_CODES, 404: "NoSuchKey"}


def _response_code(response: object, statuses: dict[int, str] = _STATUS_CODES) -> str:
    """The error code of a failed response: the code the store named, else the one its HTTP status means."""
    code = _error_code(getattr(response, "error", None))
    if code != "Error":
        return code
    return statuses.get(getattr(response, "status_code", None), "Error")


_CREDENTIAL_CODES = {"InvalidAccessKeyId", "SignatureDoesNotMatch", "InvalidArgument", "InvalidClientTokenId"}
# 403s that a bucket policy does not fix: the store's own sentence (scrubbed) says what to fix.
# A store client's own fixed advice for a connection it could not open (no HTTP status, no store code).
_CONNECTION_ADVICE_CODES = {"HttpsNotServed", "TlsHandshakeRefused", "TlsConnectionFailed"}
_SHOWN_TEXT_CODES = _CREDENTIAL_CODES | {"RequestTimeTooSkewed", "ExpiredToken"} | _CONNECTION_ADVICE_CODES
# The only refusal a policy grant fixes; _response_code gives it to a 403 that names no code.
_ACCESS_DENIED = "AccessDenied"


_SCRUB = [
    re.compile(pattern)
    for pattern in (
        r"https?://\S+",  # URLs
        r"arn:\S+",  # ARNs
        r"\b(?:AKIA|ASIA|AIDA|AROA|AGPA|ANPA|ANVA|APKA)[A-Z0-9]{8,}\b",  # access key ids
        r"(?i:signature)[=:]\s*\S+",  # a named signature
        r"\b[A-Za-z0-9+/=_-]{32,}\b",  # long tokens: signatures, secrets, hashes
        r"\b(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?::\d+)?\b",  # hosts
        r"\b\d{12}\b",  # account ids
    )
]
_TEXT_LIMIT = 200
# Only this much of the store's text is scanned: what is shown is cut to _TEXT_LIMIT anyway,
# and the host pattern costs more than linear time on a long run of "a.a.a." text.
_SCAN_LIMIT = 4 * _TEXT_LIMIT


def _scrubbed(text: str) -> str:
    """The store's words without anything shaped like a key id, account id, ARN, URL, host or signature."""
    if len(text) > _SCAN_LIMIT:
        # Cut at a space, so no key, host or token is split into a part too short for its pattern.
        text = text[:_SCAN_LIMIT].rsplit(" ", 1)[0]
    for pattern in _SCRUB:
        text = pattern.sub("[removed]", text)
    if len(text) > _TEXT_LIMIT:
        text = text[:_TEXT_LIMIT].rsplit(" ", 1)[0].rstrip(",;:") + " …"
    return text


def _reason(response: object, statuses: dict[int, str] = _STATUS_CODES) -> str:
    """The code, plus the store's own words when it names a wrong credential, a clock skew or an expired token, scrubbed.

    Those words say which field or setting to fix. Other refusals (AccessDenied) can name the caller's principal,
    so only the code is shown for them.
    """
    code = _response_code(response, statuses)
    if code not in _SHOWN_TEXT_CODES:
        return f"({code})"
    text = _scrubbed(str(getattr(response, "error", "") or ""))
    return text if text else f"({code})"


# The code of an access check that raised unexpectedly (a malformed answer, a bug of ours): not a store's answer, so no store code.
_CHECK_FAILED = "CheckFailed"


def _skip_reason(code: str) -> str:
    """Why init skips a bucket or folder: refused (only AccessDenied), missing, its check failed unexpectedly, or not listed."""
    if code == _ACCESS_DENIED:
        return "access_denied"
    if code == _CHECK_FAILED:
        return "check_failed"
    return "not_found" if code in _NOT_FOUND_CODES else "not_listed"


class _AccessProblem(str):
    """The words of an access problem, with the store's error code kept apart for logs and notifications."""

    code: str = "Error"
    raised: BaseException | None = None      # the exception a check raised, when the problem is only that
    codes: tuple[str, ...] = ()              # every code of a problem that joins several, the refusal first

    def __new__(
        cls, text: str, code: str, raised: BaseException | None = None, codes: tuple[str, ...] = (),
    ) -> "_AccessProblem":
        problem = super().__new__(cls, text)
        problem.code = code
        problem.raised = raised
        problem.codes = codes or (code,)
        return problem


# Without a bucket choice the access test probes buckets one after another; this many unexpected raises in a row end it.
_MAX_RAISED_CHECKS_IN_A_ROW = 3


class _BucketGone(Exception):
    """The store answered NoSuchBucket: the bucket was deleted at the source."""


class _ObjectGone(Exception):
    """The store answered 404 for the object: it is no longer at its key."""


class S3CompatibleDataSourceEntitiesProcessor(DataSourceEntitiesProcessor):
    """S3-compatible processor that extends the base processor with S3-specific placeholder record logic."""

    def __init__(
        self,
        logger: Logger,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        base_console_url: str = "https://s3.console.aws.amazon.com",
        parent_url_generator: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__(logger, data_store_provider, config_service)
        self.base_console_url = base_console_url
        # Default to S3 format if no generator provided (for backward compatibility)
        self.parent_url_generator = parent_url_generator or (
            lambda parent_external_id: get_parent_weburl_for_s3(parent_external_id, base_console_url)
        )


class S3CompatibleBaseConnector(BaseConnector):
    """
    Base connector for S3-compatible storage systems.

    This abstract base class provides common functionality for syncing data from
    S3-compatible object storage (AWS S3, MinIO, etc.). Subclasses must implement
    the abstract methods to provide storage-specific behavior.
    """

    # What a key refused AccessDenied needs; a store whose keys are not IAM principals (R2) says its own.
    access_grant_hint = "Give the key s3:ListBucket and s3:GetObject on the refused one(s)."
    # What a key that cannot list the buckets needs; a store whose keys are not IAM principals (R2) says its own.
    list_grant_hint = "The key needs s3:ListAllMyBuckets."

    # Keys per ListObjectsV2 page, the most S3 returns; batch_size stays the graph write size.
    list_page_size = 1000
    # Buckets synced at once; botocore's default pool of 10 connections covers them.
    bucket_concurrency = 4

    def __init__(
        self,
        app: App,
        logger: Logger,
        data_entities_processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        config_service: ConfigurationService,
        connector_id: str,
        scope: str,
        created_by: str,
        connector_name: Connectors,
        filter_key: str,
        base_console_url: str = "https://s3.console.aws.amazon.com",
    ) -> None:
        super().__init__(
            app,
            logger,
            data_entities_processor,
            data_store_provider,
            config_service,
            connector_id,
            scope,
            created_by
        )

        self.connector_name = connector_name
        self.connector_id = connector_id
        self.filter_key = filter_key
        self.base_console_url = base_console_url

        # Initialize sync point for tracking record changes
        def _create_sync_point(sync_data_point_type: SyncDataPointType) -> SyncPoint:
            return SyncPoint(
                connector_id=self.connector_id,
                org_id=self.data_entities_processor.org_id,
                sync_data_point_type=sync_data_point_type,
                data_store_provider=self.data_store_provider,
            )

        self.record_sync_point = _create_sync_point(SyncDataPointType.RECORDS)

        self.data_source: Any | None = None  # Will be S3DataSource or MinIODataSource
        self.batch_size = 100
        # Per bucket, records moved during this listing, by id, to the external id they moved from:
        # two new copies of a deleted object must not both take its record before the
        # batch naming it is saved, and the batch saves each move in place.
        self._moved_record_ids: dict[str, dict[str, str]] = {}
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
        self.region: str | None = None
        self.bucket_regions: dict[str, str] = {}  # Cache for bucket-to-region mapping
        # Folder records already upserted during the current sync run, keyed by
        # "{bucket}/{segment}". Cleared at the start of every run_sync so a
        # folder removed between runs is still re-created.
        self._ensured_folders: set[str] = set()
        # Personal scope's creator, looked up once per run; a failed lookup is never kept.
        self._creator: User | None = None
        # Set when a bucket of this full sync was not listed to the end; asyncio runs the buckets on one thread.
        self._skipped_part_of_a_bucket = False
        # Set when every bucket of the run was refused, so no bucket was read at all.
        self._read_no_bucket = False
        # Per run, for one notification at its end: buckets the key may not list, buckets
        # whose listing failed at the source, and buckets whose sync failed here, with why.
        self._unreadable_buckets: dict[str, str] = {}
        self._unlisted_buckets: dict[str, str] = {}
        self._failed_buckets: dict[str, str] = {}
        # Buckets this run left for removal by the next one: the store named them NoSuchBucket for the first
        # time, or their removal did not finish.
        self._removal_pending: set[str] = set()
        # Buckets named as refused whose other folders failed for another reason: not a run that only met refusals.
        self._refused_among_failures: set[str] = set()
        # A folder that failed to list, as (reason, code), until its bucket's folders are all listed;
        # then a folder of a bucket with a readable folder, by "bucket/folder/", skipped on its own.
        self._prefix_problems: dict[tuple[str, str], tuple[str, str]] = {}
        self._folder_problems: dict[str, tuple[str, str]] = {}
        # Bucket groups written in this full sync, after the bucket's first listed page, so a
        # bucket the key cannot read gets no empty group; None in an incremental run, which
        # leaves groups as they are.
        self._bucket_groups_written: set[str] | None = None
        self._bucket_creation_ms: dict[str, int] = {}

        # Initialize filter collections
        self.sync_filters: FilterCollection = FilterCollection()
        self.indexing_filters: FilterCollection = FilterCollection()

    def get_app_users(self, users: list[User]) -> list[AppUser]:
        """Convert User objects to AppUser objects for S3-compatible connectors."""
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

    @abstractmethod
    async def init(self) -> bool:
        """Initialize the connector. Must be implemented by subclasses."""
        pass

    @abstractmethod
    async def _build_data_source(self) -> object:
        """Build the data source (S3DataSource or MinIODataSource). Must be implemented by subclasses."""
        pass

    @abstractmethod
    def _generate_web_url(self, bucket_name: str, normalized_key: str) -> str:
        """Generate the web URL for an object. Must be implemented by subclasses."""
        pass

    @abstractmethod
    def _generate_parent_web_url(self, parent_external_id: str) -> str:
        """Generate the web URL for a parent folder/directory. Must be implemented by subclasses."""
        pass

    async def run_sync(self) -> None:
        """Runs a full synchronization from buckets."""
        async with self._shared_client():
            await self._run_full_sync()

    async def _run_full_sync(self) -> None:
        self.logger.info(f"Starting {self.connector_name.value} full sync.")

        if not self.data_source:
            raise ConnectionError(f"{self.connector_name.value} connector is not initialized.")

        self._start_run(full=True)

        # Reload sync and indexing filters to pick up configuration changes
        self.sync_filters, self.indexing_filters = await load_connector_filters(
            self.config_service, self.filter_key, self.connector_id, self.logger
        )

        if self.scope == ConnectorScope.TEAM.value:
            await self.data_entities_processor.ensure_team_app_edge(
                self.connector_id
            )
        else:
            creator = await self._creator_or_raise()
            await self.data_entities_processor.on_new_app_users(self.get_app_users([creator]))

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
        list_buckets_payload: list[dict] | None = None
        if self.bucket_name:
            buckets_to_sync = [self.bucket_name]
            self.logger.info(f"Using configured bucket: {self.bucket_name}")
        elif selected_buckets:
            buckets_to_sync = selected_buckets
            self.logger.info(f"Using filtered buckets: {buckets_to_sync}")
        else:
            self.logger.info("Listing all buckets...")
            list_buckets_payload = await self._list_buckets_or_raise()
            buckets_to_sync = await self._unfiltered_bucket_names(list_buckets_payload, sync_filters)
            self.logger.info(f"Found {len(buckets_to_sync)} bucket(s) to sync")

        target_names = {n for n in buckets_to_sync if n}
        bucket_creation_ms = _bucket_creation_dates_from_list_buckets(
            list_buckets_payload, target_names
        )
        # Single-bucket or filter mode: reuse ListBuckets to resolve CreationDate
        if not list_buckets_payload and target_names:
            try:
                extra = await self._list_all_buckets()
                if extra.success:
                    bucket_creation_ms = _bucket_creation_dates_from_list_buckets(
                        extra.data["Buckets"], target_names
                    )
            except Exception as e:
                self.logger.warning(
                    f"Failed to fetch bucket creation dates via list_buckets: {e}"
                )

        # Fetch and cache regions for all buckets
        self.logger.info(f"Fetching regions for {len(buckets_to_sync)} bucket(s)...")
        for bucket_name in buckets_to_sync:
            if bucket_name:
                await self._get_bucket_region(bucket_name)

        self._bucket_creation_ms = bucket_creation_ms
        await self._sync_buckets(buckets_to_sync)
        await self._report_bucket_problems(
            [b for b in buckets_to_sync if b], chosen=bool(self.bucket_name or selected_buckets)
        )

        self.logger.info(f"{self.connector_name.value} full sync completed.")

    def _start_run(self, *, full: bool) -> None:
        """Reset what one run collects."""
        # Per run, so folder edges are still rebuilt on every full sync; the memo only removes repeats within one run.
        self._ensured_folders.clear()
        self._creator = None
        self._skipped_part_of_a_bucket = False
        self._read_no_bucket = False
        self._unreadable_buckets = {}
        self._unlisted_buckets = {}
        self._failed_buckets = {}
        self._removal_pending = set()
        self._refused_among_failures = set()
        self._prefix_problems = {}
        self._folder_problems = {}
        self._bucket_groups_written = set() if full else None
        self._bucket_creation_ms = {}

    async def _ensure_bucket_group(self, bucket_name: str) -> None:
        """Write the bucket's group once per full sync, so its edges are re-created."""
        if self._bucket_groups_written is None or bucket_name in self._bucket_groups_written:
            return
        await self._create_record_groups_for_buckets([bucket_name], self._bucket_creation_ms)
        self._bucket_groups_written.add(bucket_name)

    async def _report_bucket_problems(self, attempted: list[str], *, chosen: bool) -> None:
        """One notification per kind of bucket problem this run had; fail the run only if no bucket synced.

        A bucket the source refused, could not list or failed to sync is skipped and the run goes
        on: its records are kept and the run ends partial, so the next full sync tries it again.
        A folder that cannot be read next to a readable folder of its bucket is skipped on its own.
        Each skipped bucket gets one WARNING line (bucket and error code) and appears by name and
        error code in the notification; the source's message text is never shown. ``chosen`` says
        the user picked the buckets, so an unreadable one is an error; otherwise it is a bucket
        the key can list but was never given.
        """
        def names(buckets: dict[str, str]) -> str:
            listed = sorted(buckets)
            shown = ", ".join(f"{b} ({buckets[b]})" for b in listed[:10])
            return f"{shown} and {len(listed) - 10} more" if len(listed) > 10 else shown

        skipped: dict[str, tuple[str, str]] = dict(self._folder_problems)
        for reason, buckets in (
            ("access_denied", self._unreadable_buckets),
            ("not_listed", self._unlisted_buckets),
            ("sync_failed", self._failed_buckets),
        ):
            skipped.update({bucket: (reason, code) for bucket, code in buckets.items()})
        for bucket, (reason, code) in sorted(skipped.items()):
            log_event(
                self.logger, "connector.bucket_skipped", level=logging.WARNING,
                connector_id=self.connector_id, bucket=bucket, reason=reason, error_code=code,
            )

        if self._unreadable_buckets:
            # The store's own grant sentence (R2 names its API token, not an IAM policy).
            hint = "" if chosen else " Or choose the buckets to sync in the Bucket Names filter."
            await self.notify(
                type=NotificationType.CONNECTOR_AUTH_ERROR,
                severity=NotificationSeverity.ERROR if chosen else NotificationSeverity.WARNING,
                title=self._notification_title("Buckets skipped: access denied"),
                message=f"{len(self._unreadable_buckets)} bucket(s) could not be read and were skipped: "
                f"{names(self._unreadable_buckets)}. {self.access_grant_hint}{hint}",
            )
        if self._unlisted_buckets:
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.ERROR,
                title=self._notification_title("Some buckets could not be listed"),
                message=f"Could not list {len(self._unlisted_buckets)} bucket(s), skipped: "
                f"{names(self._unlisted_buckets)}. Their files are kept and the next sync retries them."
                + (
                    " A bucket the store keeps reporting as missing (NoSuchBucket) on a following sync is treated "
                    "as deleted: its records and group are removed."
                    if self._removal_pending & self._unlisted_buckets.keys() else ""
                ),
            )
        if self._failed_buckets:
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.ERROR,
                title=self._notification_title("Some buckets failed to sync"),
                message=f"{len(self._failed_buckets)} bucket(s) failed to sync and were skipped: "
                f"{names(self._failed_buckets)}. Their files are kept and the next sync retries them.",
            )
        # A bucket that failed after its folders were sorted is in the failed notice; "the rest synced" is not true of it.
        folder_problems = {
            f: problem for f, problem in self._folder_problems.items() if f.split("/", 1)[0] not in self._failed_buckets
        }
        if folder_problems:
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                severity=NotificationSeverity.WARNING,
                title=self._notification_title("Some folders could not be read"),
                message="These folders were skipped, the rest of their bucket synced: "
                f"{names({f: code for f, (_, code) in folder_problems.items()})}. "
                "Their files are kept and the next sync retries them.",
            )
        # Records are kept either way. With no bucket synced the run fails; with any bucket synced it ends partial.
        # A skipped folder next to a readable one is not a bucket problem, so it never fails the run.
        problems = {**self._unreadable_buckets, **self._unlisted_buckets, **self._failed_buckets}
        refused_only = not (
            self._unlisted_buckets.keys() | self._failed_buckets.keys() | self._refused_among_failures | self._removal_pending
        )
        if attempted and refused_only and all(b in self._unreadable_buckets for b in attempted):
            # Every bucket refused: each is skipped and named with its grant, as one refused bucket is. The run ends
            # with no bucket read; nothing is unlinked, and no full sync is owed, as one would read no more. The next
            # run retries them.
            self._read_no_bucket = True
            return
        if attempted and all(b in problems for b in attempted):
            # Nothing was synced, so the run must not show as a success or a partial one.
            error = f"{self.connector_name.value} sync failed for bucket(s): {names(problems)}"
            if problems.keys() & self._removal_pending:
                # A bucket the next run removes is among them. A failure that cuts a full sync short owes a full sync,
                # whose prep clears the sync points and with them the first NoSuchBucket, so the bucket would never be
                # removed. This failure owes none; the skipped buckets are kept as stored, so nothing of them is
                # unlinked (the full sync's coverage is incomplete, with its one-retry cap).
                raise IncompleteSyncError(error)
            raise RuntimeError(error)

    def _paced(self) -> AbstractAsyncContextManager[None]:
        """One request's share of the declared rate limit, shared by every bucket of the connector."""
        return self.resilience.guard() if self.resilience else nullcontext()

    def _with_retry_budget(self, client: Any) -> Any:  # noqa: ANN401 - S3Client or MinIOClient
        """Give botocore the declared retry budget: it retries throttling (503 SlowDown) and 5xx itself."""
        if self.resilience:
            client.get_session().set_default_client_config(
                AioConfig(retries={"mode": "standard", "total_max_attempts": self.resilience.max_retries + 1})
            )
        return client

    def _shared_client(self) -> AbstractAsyncContextManager[object]:
        """One data-source client for the whole run, where the data source offers it."""
        shared_client = getattr(self.data_source, "shared_client", None)
        return shared_client() if shared_client else nullcontext()

    async def _sync_buckets(self, bucket_names: list[str]) -> None:
        """Sync the buckets a few at a time; one failed bucket does not stop the others."""
        semaphore = asyncio.Semaphore(self.bucket_concurrency)

        async def sync_one(bucket_name: str) -> None:
            async with semaphore:
                try:
                    self.logger.debug(f"Syncing bucket: {bucket_name}")
                    await self._sync_bucket(bucket_name)
                except Exception as e:
                    self._skipped_part_of_a_bucket = True
                    self._failed_buckets[bucket_name] = _error_code(type(e).__name__)
                    # The text of a store or network error can name a host, an ARN or a key.
                    log_skipped_failure(
                        self.logger, "connector.bucket_sync_failed", e, include_error_text=False,
                        connector_id=self.connector_id, bucket=bucket_name,
                    )
                self.progress.advance_units("bucket")

        self.progress.set_units("bucket", 0, len([n for n in bucket_names if n]))
        async with asyncio.TaskGroup() as tasks:
            for bucket_name in bucket_names:
                if bucket_name:
                    tasks.create_task(sync_one(bucket_name))

    async def _create_record_groups_for_buckets(
        self,
        bucket_names: list[str],
        bucket_creation_epoch_ms: dict[str, int] | None = None,
    ) -> None:
        """Create or upsert record groups for buckets with appropriate permissions.
        Always processes all buckets so that edges (e.g. recordGroup->app) are
        re-created after full sync when only edges were deleted.

        Args:
            bucket_names: Bucket names to sync.
            bucket_creation_epoch_ms: Optional map of bucket name -> AWS CreationDate
                as epoch ms (from ListBuckets). Used for source_created_at / source_updated_at
                so the knowledge hub shows real dates. S3 does not expose bucket last-modified
                in ListBuckets; we use creation time for both.
        """
        if not bucket_names:
            return

        creation_map = bucket_creation_epoch_ms or {}
        record_groups = []
        for bucket_name in bucket_names:
            if not bucket_name:
                continue
            creation_ms = creation_map.get(bucket_name)
            record_group = RecordGroup(
                name=bucket_name,
                external_group_id=bucket_name,
                group_type=RecordGroupType.BUCKET,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                description=f"{self.connector_name.value} Bucket: {bucket_name}",
                web_url=self._generate_parent_web_url(bucket_name),
                # A console link, hidden as the bucket's files hide theirs.
                hide_weburl=True,
                source_created_at=creation_ms,
                source_updated_at=creation_ms,
                inherit_permissions=True,
            )
            record_groups.append((record_group, []))

        if record_groups:
            await self.data_entities_processor.on_new_record_groups(record_groups)
            self.logger.info(f"Created {len(record_groups)} record group(s) for buckets")

    def _get_date_filters(self) -> tuple[int | None, int | None]:
        """The modified date bounds from sync_filters; S3 lists no creation time, so there is no created filter."""
        modified_after_ms: int | None = None
        modified_before_ms: int | None = None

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

        return modified_after_ms, modified_before_ms

    def _pass_date_filters(
        self,
        obj: dict,
        modified_after_ms: int | None = None,
        modified_before_ms: int | None = None,
    ) -> bool:
        """Returns True if S3 object PASSES date filters (should be kept)."""
        key = obj.get("Key", "")
        is_folder = key.endswith("/")
        if is_folder:
            return True

        if not any([modified_after_ms, modified_before_ms]):
            return True

        last_modified = obj.get("LastModified")
        if not last_modified:
            return True

        obj_timestamp_ms = datetime_to_epoch_ms(last_modified)
        if obj_timestamp_ms is None:
            return True

        if modified_after_ms and obj_timestamp_ms < modified_after_ms:
            self.logger.debug(f"Skipping {key}: modified {obj_timestamp_ms} before cutoff {modified_after_ms}")
            return False
        if modified_before_ms and obj_timestamp_ms > modified_before_ms:
            self.logger.debug(f"Skipping {key}: modified {obj_timestamp_ms} after cutoff {modified_before_ms}")
            return False

        return True

    async def _list_all_buckets(self) -> S3Response:
        """Every bucket the key can list, a page at a time, keeping the region each page reports.

        AWS refuses an unpaged ListBuckets for accounts allowed more than 10,000 buckets.
        A server that ignores the paging arguments answers with the full list and no token.
        """
        buckets: list[dict] = []
        token = None
        while True:
            async with self._paced():
                response = await self.data_source.list_buckets(MaxBuckets=1000, ContinuationToken=token)
            if not response.success:
                return response
            # An account without buckets answers {"Buckets": []}; no "Buckets" key is a broken answer.
            if not isinstance(response.data, dict) or "Buckets" not in response.data:
                return S3Response(success=False, error="InvalidResponse: the response has no bucket list")
            page = response.data["Buckets"] or []
            for bucket in page:
                if bucket.get("Name") and bucket.get("BucketRegion"):
                    self.bucket_regions[bucket["Name"]] = bucket["BucketRegion"]
            buckets.extend(page)
            token = (response.data or {}).get("ContinuationToken")
            if not token:
                return S3Response(success=True, data={"Buckets": buckets})

    async def _list_buckets_or_raise(self) -> list[dict]:
        """Every bucket, or a notification and ConnectionError: an empty run must not pass for a sync."""
        response = await self._list_all_buckets()
        if not response.success:
            code = _response_code(response)
            status = getattr(response, "status_code", None)
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                title=self._notification_title("Failed to list buckets"),
                # A grant fixes only a refusal; a wrong key, a skewed clock or a throttle is not one. A store client's
                # fixed advice for a connection it could not open says what to fix instead of the credentials.
                message=f"Failed to list buckets {_reason(response)}."
                + ("" if code in _CONNECTION_ADVICE_CODES else " Check the credentials.")
                + (f" {self.list_grant_hint}" if code == _ACCESS_DENIED else ""),
                severity=NotificationSeverity.ERROR,
            )
            # The run's sync_run.end logs this once, so the message carries what the dropped line had.
            raise ConnectionError(f"Failed to list {self.connector_name.value} buckets ({code}" + (f", HTTP {status})" if status else ")"))
        return response.data["Buckets"]

    async def _unfiltered_bucket_names(self, listed: list[dict], sync_filters: FilterCollection) -> list[str]:
        """Listed buckets plus the stored ones: a deleted bucket drops out of ListBuckets,
        and only syncing it again sees NoSuchBucket and removes its records."""
        names = [b.get("Name") for b in listed if b.get("Name")]
        try:
            groups = await self.data_entities_processor.get_nodes_by_filters(
                collection=CollectionNames.RECORD_GROUPS.value,
                filters={"connectorId": self.connector_id, "groupType": RecordGroupType.BUCKET.value},
            )
        except Exception as e:  # the listed buckets still sync; the stored ones are retried next run
            self.logger.warning(f"Could not read the stored buckets: {e}")
            groups = []
        stored = sorted({g.get("externalGroupId") for g in groups if isinstance(g, dict)} - {None, ""} - set(names))
        return [n for n in names + stored if name_passes_filter(sync_filters, "buckets", n)]

    async def _get_bucket_region(self, bucket_name: str) -> str:
        """Get the region for a bucket, using cache if available."""
        if bucket_name in self.bucket_regions:
            return self.bucket_regions[bucket_name]

        if not self.data_source:
            self.logger.warning(f"Cannot fetch region for bucket {bucket_name}: data_source not initialized")
            return self.region or "us-east-1"

        try:
            async with self._paced():
                response = await self.data_source.get_bucket_location(Bucket=bucket_name)
            if response.success and response.data:
                location = response.data.get("LocationConstraint")
                region = "us-east-1" if location is None or location == "" else location
                self.bucket_regions[bucket_name] = region
                self.logger.debug(f"Cached region for bucket {bucket_name}: {region}")
                return region
            else:
                self.logger.warning(
                    f"Failed to get region for bucket {bucket_name}: {response.error}. "
                    f"Using configured region {self.region or 'us-east-1'}"
                )
        except Exception as e:
            self.logger.warning(
                f"Error fetching region for bucket {bucket_name}: {e}. "
                f"Using configured region {self.region or 'us-east-1'}"
            )

        return self.region or "us-east-1"

    async def _sync_bucket(self, bucket_name: str) -> None:
        """Sync a bucket, or only the folders the folder filter names."""
        sync_filters = self.sync_filters if hasattr(self, 'sync_filters') and self.sync_filters else FilterCollection()
        scope = FolderScope.from_filters(sync_filters)
        if not scope.is_everything:
            self.logger.debug(f"Folder filter for bucket {bucket_name}: {scope.describe()}")
        recorded = await recorded_ids(self.data_entities_processor, self.connector_id, bucket_name)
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
            try:
                prefix_listed, prefix_complete = await self._sync_bucket_prefix(
                    bucket_name, prefix, scope, recorded, unrecorded
                )
            except _BucketGone:
                if not recorded and not await self._group_is_stored(bucket_name):
                    # Already removed: nothing of it is stored. A bucket still named in the settings stays reported as
                    # missing, without a removal to retry. NoSuchBucket is the whole bucket, not the first folder.
                    for key in [k for k in self._prefix_problems if k[0] == bucket_name]:
                        del self._prefix_problems[key]
                    self._unlisted_buckets[bucket_name] = "NoSuchBucket"
                    return
                # Handled: its records and group are removed, so it is not a bucket this run skipped.
                self._unlisted_buckets.pop(bucket_name, None)
                for key in [k for k in self._prefix_problems if k[0] == bucket_name]:
                    del self._prefix_problems[key]
                if not await remove_container(
                    self.data_entities_processor, self.connector_id, bucket_name,
                    f"now that {bucket_name} no longer exists", self.logger,
                ):
                    # Still reported until it is gone; the next sync, told NoSuchBucket again, retries the removal.
                    # What is left of it was not seen, so a full sync must not unlink it.
                    self._skipped_part_of_a_bucket = True
                    self._failed_buckets[bucket_name] = "RemovalFailed"
                    self._removal_pending.add(bucket_name)
                return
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
            # Only a bucket with stored records or a stored group needs the full sync to keep its
            # hands off; one never read (the key can list it but not read it) must not stop every
            # full sync's cleanup. A group not written this run would otherwise lose its edges.
            if recorded or await self._unwritten_group_is_stored(bucket_name):
                self._skipped_part_of_a_bucket = True
            self.logger.info(f"Not removing records in bucket {bucket_name}: a listing did not cover every object")
        await clean_up_scope(
            self.data_entities_processor, self.record_sync_point, self.connector_id, bucket_name, scope, self.logger
        )

    async def _has_keys(self, bucket_name: str, prefix: str) -> bool:
        """Whether any key of the bucket starts with ``prefix``; raises when the store does not say."""
        async with self._paced():
            response = await self.data_source.list_objects_v2(Bucket=bucket_name, MaxKeys=1, Prefix=prefix)
        if not response.success:
            # A key allowed to list only some folders cannot read what lies outside them;
            # a gone bucket is left to the listing of its folders.
            if _response_code(response) == _ACCESS_DENIED or _error_code(response.error) == "NoSuchBucket":
                return False
            raise ConnectionError(response.error or "Unknown error")
        data = response.data or {}
        contents = data.get("Contents") or []
        if not contents:
            if data.get("IsTruncated"):
                raise ConnectionError("A truncated page with no keys")
            return False
        return str(contents[0].get("Key", "")).startswith(prefix)

    def _sort_listing_problems(self, bucket_name: str, prefixes: list[str]) -> None:
        """A bucket whose every listed folder failed is skipped; a bucket with a readable folder only has the failed folders skipped."""
        failed = {p: self._prefix_problems.pop((bucket_name, p)) for p in prefixes if (bucket_name, p) in self._prefix_problems}
        if not failed:
            return
        if len(failed) == len(prefixes):
            # A refusal is named first whatever the folder order: it is the cause a grant fixes.
            reason, code = min(failed.values(), key=lambda problem: problem[0] != "access_denied")
            target = self._unreadable_buckets if reason == "access_denied" else self._unlisted_buckets
            target.setdefault(bucket_name, code)
            if any(other != "access_denied" for other, _ in failed.values()):
                self._refused_among_failures.add(bucket_name)
            return
        for prefix, problem in failed.items():
            self._folder_problems[f"{bucket_name}/{prefix}"] = problem

    async def _group_is_stored(self, bucket_name: str) -> bool:
        """Whether the bucket's group is stored, written by this run or before it. A failed read counts as yes."""
        try:
            groups = await self.data_entities_processor.get_nodes_by_filters(
                collection=CollectionNames.RECORD_GROUPS.value,
                filters={
                    "connectorId": self.connector_id,
                    "groupType": RecordGroupType.BUCKET.value,
                    "externalGroupId": bucket_name,
                },
                raise_on_error=True,
            )
        except Exception as e:
            # A graph driver's error text can name hosts and users; the line carries its class only.
            log_failure(
                self.logger, "connector.bucket_group_check_failed", e, level=logging.WARNING, include_error_text=False,
                connector_id=self.connector_id, bucket=bucket_name,
            )
            return True
        return bool(groups)

    async def _unwritten_group_is_stored(self, bucket_name: str) -> bool:
        """Whether the bucket has a stored group this full sync has not written. Unsure counts as yes."""
        if self._bucket_groups_written is not None and bucket_name in self._bucket_groups_written:
            return False
        try:
            groups = await self.data_entities_processor.get_nodes_by_filters(
                collection=CollectionNames.RECORD_GROUPS.value,
                filters={
                    "connectorId": self.connector_id,
                    "groupType": RecordGroupType.BUCKET.value,
                    "externalGroupId": bucket_name,
                },
                raise_on_error=True,
            )
        except Exception as e:
            # A graph driver's error text can name hosts and users; the line carries its class only.
            log_failure(
                self.logger, "connector.bucket_group_check_failed", e, level=logging.WARNING, include_error_text=False,
                connector_id=self.connector_id, bucket=bucket_name,
            )
            return True
        return bool(groups)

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
                revision = make_s3_composite_revision(bucket_name, key.lstrip("/"), obj.get("ETag", "").strip('"') or None)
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
                record, permissions = await self._process_s3_object(obj, bucket_name)
                if record:
                    await self._save_records(*self._split_moves([(record, permissions)], bucket_name))
                elif holder is not None:
                    listed.add(held_at)
            except Exception as e:
                log_skipped_part(self.logger, e, f"Error giving {key} the record of its content: {e}")
                if holder is not None:
                    # Keep the record rather than delete content that is still listed.
                    listed.add(holder.external_record_id or "")

    async def _sync_bucket_prefix(
        self, bucket_name: str, prefix: str, scope: FolderScope, recorded: Container[str], unrecorded: list[dict],
    ) -> tuple[set[str], bool]:
        """Sync objects under one prefix of a bucket ("" for all of it), with pagination and incremental sync.

        Returns the record ids the listing keeps, and whether it covered every object.
        """
        if not self.data_source:
            raise ConnectionError(f"{self.connector_name.value} connector is not initialized.")

        sync_filters = self.sync_filters if hasattr(self, 'sync_filters') and self.sync_filters else FilterCollection()

        extensions_filter = sync_filters.get(SyncFilterKey.FILE_EXTENSIONS)
        if extensions_filter and not extensions_filter.is_empty():
            self.logger.debug(
                f"File extensions filter active for bucket {bucket_name}: "
                f"operator={extensions_filter.operator_value}, extensions={extensions_filter.value}"
            )

        user_date_filters = self._get_date_filters()
        modified_after_ms, modified_before_ms = user_date_filters

        # Each listed prefix keeps its own continuation token and last sync time.
        sync_point_key = generate_record_sync_point_key(
            RecordType.FILE.value, "bucket", f"{bucket_name}/{prefix}" if prefix else bucket_name
        )
        sync_point = await self.record_sync_point.read_sync_point(sync_point_key)
        continuation_token = sync_point.get("continuation_token") if sync_point else None
        last_sync_time = sync_point.get("last_sync_time") if sync_point else None
        # A run resumed from a saved token never sees the pages before it.
        resumed = continuation_token is not None
        listing_started_at = sync_point.get("listing_started_at") if resumed else get_epoch_timestamp_in_ms()

        if last_sync_time:
            user_modified_after_ms = modified_after_ms
            if user_modified_after_ms:
                modified_after_ms = max(user_modified_after_ms, last_sync_time)
                self.logger.debug(
                    f"Merging modified_after filter for incremental sync: {modified_after_ms}"
                )
            else:
                modified_after_ms = last_sync_time
                self.logger.debug(f"Using last_sync_time for incremental sync: {modified_after_ms}")

        batch_records = []
        self._moved_record_ids[bucket_name] = {}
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
        listing_failed = bucket_gone = False
        failed = FailedItems()
        max_timestamp = last_sync_time if last_sync_time else 0
        listed: set[str] = set()
        unjudged = False
        # A refused position is dropped once; refused again, the listing fails as any other.
        restarted = False

        while has_more:
            listing = False
            try:
                async with self._paced():
                    listing = True
                    response = await self.data_source.list_objects_v2(
                        Bucket=bucket_name,
                        MaxKeys=self.list_page_size,
                        ContinuationToken=continuation_token,
                        Prefix=prefix or None,
                    )
                    listing = False

                    if not response.success:
                        error_msg = response.error or "Unknown error"
                        status = getattr(response, "status_code", None)
                        if (
                            continuation_token
                            and not restarted
                            and status == HttpStatusCode.BAD_REQUEST.value
                            and error_msg.startswith("InvalidArgument")
                        ):
                            # A saved position the store no longer takes would fail every run; list from the start.
                            self.logger.warning(
                                f"Listing of bucket {bucket_name} refused its saved position ({error_msg}); "
                                "listing the bucket again from the start"
                            )
                            await self.notify(
                                type=NotificationType.CONNECTOR_SYNC_ERROR,
                                severity=NotificationSeverity.WARNING,
                                title=self._notification_title("Bucket listed again from the start"),
                                message=f"The saved listing position for bucket '{bucket_name}' was no longer "
                                "valid, so this sync lists the whole bucket again.",
                            )
                            await self.record_sync_point.update_sync_point(
                                sync_point_key, {"continuation_token": None, "listing_started_at": None}
                            )
                            continuation_token = None
                            resumed = False
                            self._resumed_buckets.discard(bucket_name)
                            parked.clear()
                            self._parked_marker_folders = {
                                i for i in self._parked_marker_folders if not i.startswith(f"{bucket_name}/")
                            }
                            restarted = True
                            listing_started_at = get_epoch_timestamp_in_ms()
                            continue
                        # Only this code proves the bucket is gone; access and network errors prove nothing.
                        bucket_gone = _error_code(error_msg) == "NoSuchBucket"
                        code = _response_code(response)
                        # Only AccessDenied is a refusal a grant fixes; a skewed clock or an expired token is a 403 too.
                        if code == _ACCESS_DENIED:
                            log_event(
                                self.logger, "connector.bucket_list_denied", level=logging.WARNING,
                                connector_id=self.connector_id, bucket=bucket_name, status=status, error_code=code,
                            )
                            self._prefix_problems.setdefault((bucket_name, prefix), ("access_denied", code))
                        else:
                            log_event(
                                self.logger, "connector.bucket_list_failed", level=logging.WARNING,
                                connector_id=self.connector_id, bucket=bucket_name, status=status, error_code=code,
                            )
                            self._prefix_problems.setdefault((bucket_name, prefix), ("not_listed", code))
                        listing_failed = True
                        has_more = False
                        continue

                    await self._ensure_bucket_group(bucket_name)

                    objects_data = response.data or {}
                    # S3 leaves "Contents" out of an empty page, which can still be truncated.
                    objects = objects_data.get("Contents") or []
                    self.logger.debug(
                        f"Processing {len(objects)} objects from bucket {bucket_name}"
                    )

                    for obj in objects:
                        obj_ts = cutoff_ts = None
                        legacy_id = ""
                        own_processing = False
                        judged = False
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

                            if last_sync_time and not self._pass_date_filters(obj, modified_after_ms, modified_before_ms):
                                if not is_folder and f"{bucket_name}/{key.lstrip('/')}" not in recorded:
                                    # Its content may be held by another key's record; decided once every prefix is listed.
                                    unrecorded.append(obj)
                                continue

                            last_modified = obj.get("LastModified")
                            if last_modified:
                                obj_ts = datetime_to_epoch_ms(last_modified)
                                if obj_ts is not None:
                                    max_timestamp = max(max_timestamp, obj_ts)

                            cutoff_ts = None if is_folder else obj_ts

                            # Ensure folder hierarchy exists from file path (S3 has no folder objects)
                            if is_folder:
                                path_segments = folders_above(marker_folder_path(key))
                            else:
                                path_segments = get_folder_path_segments_from_key(key)
                            if path_segments:
                                moved = self._moved_record_ids.get(bucket_name, {})
                                folder_ids = {f"{bucket_name}/{s}" for s in path_segments}
                                if any(
                                    queued.id in moved and {moved[queued.id], queued.external_record_id} & folder_ids
                                    for queued, _ in batch_records
                                ):
                                    # A queued move leaves or takes one of these folders' IDs ("d/" leaving
                                    # "bucket/d/" for "bucket/d", which "d//" or "d//x" needs): saved first, so
                                    # a folder neither takes the record moving away nor stands where it goes.
                                    await self._save_records(*self._split_moves(batch_records, bucket_name))
                                    batch_records = []
                                await self._ensure_parent_folders_exist(bucket_name, path_segments, key)

                            own_id = folder_id or f"{bucket_name}/{key.lstrip('/')}"
                            if (is_folder or own_id in self._listed_marker_ids) and any(
                                queued.external_record_id == own_id for queued, _ in batch_records
                            ):
                                # The file "d" is queued and this is its marker "d/", or the other way round:
                                # saved first, so the lookup by ID finds it.
                                await self._save_records(*self._split_moves(batch_records, bucket_name))
                                batch_records = []

                            own_processing = True
                            record, permissions = await self._process_s3_object(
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
                                    await self._save_records(*self._split_moves(batch_records, bucket_name))
                                    batch_records = []
                            elif key.lstrip("/"):
                                # The processor returns no record for a real key only on an error.
                                failed.add(cutoff_ts)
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
                            if not own_processing:
                                # A folder or batch write failed: other stored records may be unwritten,
                                # so the full sync must not unlink what this listing did not save.
                                self._skipped_part_of_a_bucket = True
                            continue

                    has_more = objects_data.get("IsTruncated", False)
                    continuation_token = objects_data.get("NextContinuationToken")
                    if has_more and not continuation_token:
                        self.logger.warning(f"Listing of bucket {bucket_name} is truncated but has no continuation token")
                        # A failed listing like any other: it counts when the folders are sorted.
                        self._prefix_problems.setdefault((bucket_name, prefix), ("not_listed", "InvalidResponse"))
                        listing_failed = True
                        has_more = False
                        continue

                    # A saved token marks the pages before it done: their records are written first,
                    # and after a failed object the token stays before it.
                    if continuation_token and not failed.count and not parked:
                        if batch_records:
                            await self._save_records(*self._split_moves(batch_records, bucket_name))
                            batch_records = []
                        await self.record_sync_point.update_sync_point(
                            sync_point_key,
                            {
                                "continuation_token": continuation_token,
                                "listing_started_at": listing_started_at,
                                "no_such_bucket": None,
                            },
                        )

            except Exception as e:
                if not listing:
                    # Our own failure (a graph or sync point write), not the store's: the bucket
                    # fails, and the run fails once the other buckets are synced.
                    raise
                log_failure(
                    self.logger, "connector.bucket_list_failed", e, level=skipped_part_level(e), include_error_text=False,
                    connector_id=self.connector_id, bucket=bucket_name,
                )
                self._prefix_problems.setdefault((bucket_name, prefix), ("not_listed", _error_code(type(e).__name__)))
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
                        await self._save_records(*self._split_moves(batch_records, bucket_name))
                    except Exception:
                        await self._clear_resume_token(sync_point_key, bucket_name)
                        raise
                    batch_records = []
                try:
                    batch_records = await self._process_parked(bucket_name, parked, failed, listed)
                except Exception:
                    await self._clear_resume_token(sync_point_key, bucket_name)
                    raise

        if batch_records:
            try:
                await self._save_records(*self._split_moves(batch_records, bucket_name))
            except Exception:
                # The unsaved records sit on pages a resume token would skip, so
                # clear it and let the error fail the sync; no checkpoint is written.
                try:
                    await self.record_sync_point.update_sync_point(sync_point_key, {"continuation_token": None})
                except Exception as clear_error:
                    log_skipped_part(
                        self.logger, clear_error, f"Failed to clear the resume token for bucket {bucket_name}: {clear_error}"
                    )
                raise

        # Objects are listed by name, not time, so a checkpoint after a partial
        # listing would skip the older objects it never reached. The saved
        # continuation_token lets the next run resume.
        if failed.count:
            self.logger.warning(
                f"{failed.count} objects in bucket {bucket_name} failed to process; "
                "the next sync retries them"
            )
            # A saved resume token would skip the pages holding the failures.
            await self.record_sync_point.update_sync_point(sync_point_key, {"continuation_token": None})
        if bucket_gone:
            # One answer can come from a server restarted without its volume; remove only on a second run in a row.
            if sync_point and sync_point.get("no_such_bucket"):
                raise _BucketGone(bucket_name)
            await self.record_sync_point.update_sync_point(sync_point_key, {"no_such_bucket": True})
            self._removal_pending.add(bucket_name)
        if listing_failed:
            return listed, False
        checkpoint = listing_checkpoint(failed.checkpoint(max_timestamp), listing_started_at)
        # The listing reached its end, so the saved token is spent even when no time was seen.
        done: dict[str, Any] = {"continuation_token": None, "listing_started_at": None, "no_such_bucket": None}
        if checkpoint and checkpoint > 0:
            done["last_sync_time"] = checkpoint
        await self.record_sync_point.update_sync_point(sync_point_key, done)

        return listed, not (resumed or unjudged)

    def _split_moves(
        self, batch: list[tuple[FileRecord, list[Permission]]], bucket_name: str
    ) -> tuple[list[tuple[FileRecord, list[Permission]]], list[tuple[str, FileRecord, list[Permission]]]]:
        """Split a batch into new or changed records and moves (old external id, record, permissions)."""
        records, moves = [], []
        for record, permissions in batch:
            moved_from = self._moved_record_ids.get(bucket_name, {}).get(record.id)
            if moved_from and moved_from != record.external_record_id:
                moves.append((moved_from, record, permissions))
            else:
                records.append((record, permissions))
        return records, moves

    async def _save_records(
        self,
        records: list[tuple[FileRecord, list[Permission]]],
        moves: list[tuple[str, FileRecord, list[Permission]]],
    ) -> None:
        # A move is saved in place, keeping its indexed content; on_new_records would
        # take it for a new record and index it again. Moves go first so a new object
        # at a moved record's old key is not written onto that record.
        records, moves = await moves_not_yet_saved(self.data_entities_processor, self.connector_id, records, moves)
        if moves:
            await self.data_entities_processor.on_records_moved(moves)
        if records:
            await self.data_entities_processor.on_new_records(records)

    async def _clear_resume_token(self, sync_point_key: str, bucket_name: str) -> None:
        """Drop the saved listing position, so the next run lists the bucket from the start."""
        try:
            await self.record_sync_point.update_sync_point(sync_point_key, {"continuation_token": None})
        except Exception as clear_error:
            log_skipped_part(
                self.logger, clear_error, f"Failed to clear the resume token for bucket {bucket_name}: {clear_error}"
            )

    async def _process_parked(
        self, bucket_name: str, parked: list[tuple[dict, list[str], str, int | None]], failed: FailedItems,
        listed: set[str],
    ) -> list[tuple[Record, list[Permission]]]:
        """Process the objects whose folder waited for its marker, once the listing has listed every
        key: a marker it reached has moved its record there, and one it did not is gone. Fewer
        folders above first: a parked marker comes before what needs its folder ("/d//" before "//d///")."""
        records: list[tuple[Record, list[Permission]]] = []
        for obj, segments, legacy_id, cutoff_ts in sorted(parked, key=lambda item: len(item[1])):
            key = obj.get("Key", "")
            if key.endswith("/"):
                self._parked_marker_folders.discard(f"{bucket_name}/{marker_folder_path(key)}")
            moved = self._moved_record_ids.get(bucket_name, {})
            folder_ids = {f"{bucket_name}/{s}" for s in segments}
            if any(queued.id in moved and {moved[queued.id], queued.external_record_id} & folder_ids for queued, _ in records):
                # As in the listing: a queued move to one of these folders' IDs is saved before they are written.
                await self._save_records(*self._split_moves(records, bucket_name))
                records = []
            try:
                await self._ensure_parent_folders_exist(bucket_name, segments)
                record, permissions = await self._process_s3_object(obj, bucket_name)
            except Exception as e:
                log_skipped_part(self.logger, e, f"Error processing object {key}: {e}")
                record, permissions = None, []
            if record:
                if legacy_id in self._legacy_markers_found:
                    listed.add(legacy_id)
                if key.endswith("/") and record.external_record_id == legacy_marker_id(bucket_name, key):
                    # Kept at its raw key beside a file's record.
                    listed.add(record.external_record_id)
                records.append((record, permissions))
                if len(records) >= self.batch_size:
                    await self._save_records(*self._split_moves(records, bucket_name))
                    records = []
                continue
            # Its stored record is kept by the listing, and must keep its links too.
            self._skipped_part_of_a_bucket = True
            failed.add(cutoff_ts)
            if legacy_id:
                listed.add(legacy_id)
                self._failed_legacy_ids.add(legacy_id)
        return records

    async def _ensure_parent_folders_exist(
        self, bucket_name: str, path_segments: list[str], key: str | None = None
    ) -> None:
        """Ensure folder records exist for each path segment (root to leaf).

        S3 list_objects only returns object keys; there are no separate folder objects.
        For each segment (e.g. 'a', 'a/b', 'a/b/c'), upsert a folder record and its edges.
        Every segment is processed once per sync run, so edges are still re-created
        on a full sync; segments already handled during *this* run are skipped.
        Without that memo the same handful of folders is re-upserted once per
        object per depth level — thousands of redundant graph round-trips on a
        bucket of any size, and profiling showed it dominating the sync.
        Process in order so parent exists before child. Aligns with Box _ensure_parent_folders_exist pattern.
        """
        if not path_segments:
            return
        timestamp_ms = get_epoch_timestamp_in_ms()
        for i, segment in enumerate(path_segments):
            external_id = f"{bucket_name}/{segment}"
            if external_id in self._ensured_folders:
                continue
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
                etag=None,
            )
            permissions = await self._create_s3_permissions(bucket_name, segment + "/")
            await self.data_entities_processor.on_new_records([(folder_record, permissions)])
            # Marked only after a successful upsert, so a failure part-way
            # through leaves the folder to be retried by the next object.
            self._ensured_folders.add(external_id)

    async def _process_s3_object(
        self, obj: dict, bucket_name: str
    ) -> tuple[FileRecord | None, list[Permission]]:
        """Process a single S3 object and convert it to a FileRecord.

        Logic:
        1. Extract path and etag from S3 object
        2. Try lookup by path (externalRecordId) - PRIMARY
           ├─ Found → Compare etags
           │   ├─ Different → Content change → Update record
           │   └─ Same → Skip (no changes)
           └─ Not Found → Try lookup by etag (externalRevisionId) - FALLBACK
               ├─ Found, and its key is gone from the bucket → Move/rename detected
               │   ├─ Reuse the record id; _moved_record_ids keeps the old external id
               │   └─ The batch saves it with on_records_moved (no re-index unless the type changed)
               └─ Not Found, or its key is still listed (a copy) → New file → Create new record
        """
        try:
            # 1. Extract path and etag from S3 object
            key = obj.get("Key", "")
            if not key:
                return None, []

            is_folder = key.endswith("/")
            is_file = not is_folder

            normalized_key = key.lstrip("/")
            if not normalized_key:
                return None, []

            last_modified = obj.get("LastModified")
            if last_modified:
                timestamp_ms = _s3_last_modified_to_epoch_ms(last_modified)
            else:
                timestamp_ms = get_epoch_timestamp_in_ms()

            # A folder marker is the folder record its key stands for, which the
            # keys of the files below it imply too.
            folder_path = marker_folder_path(normalized_key) if is_folder else ""
            external_record_id = f"{bucket_name}/{folder_path or normalized_key}"
            current_etag = obj.get("ETag", "").strip('"')
            composite_revision = (
                folder_marker_revision(bucket_name, normalized_key) if is_folder
                else make_s3_composite_revision(bucket_name, normalized_key, current_etag or None)
            )

            existing_record = await self.data_entities_processor.get_record_by_external_id(
                self.connector_id, external_record_id
            )
            if existing_record and (
                self._moved_record_ids.get(bucket_name, {}).get(existing_record.id) == external_record_id
            ):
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
                    and existing_record.external_revision_id not in (None, "", composite_revision)):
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
                    self._moved_record_ids.setdefault(bucket_name, {})[existing_record.id] = (
                        existing_record.external_record_id
                    )
            if occupant is not None and existing_record is None:
                # No record of this marker's own to move in: the one there stays its record. Deleting it
                # frees no ID (a save restores a trashed record at its ID) and detaches its children.
                existing_record = occupant
            if is_folder and not beside_file:
                self._listed_marker_ids.add(external_record_id)

            if existing_record:
                # Found by path - check if revision (composite) changed (content change)
                stored_revision = existing_record.external_revision_id or ""

                # Content changed or missing - sync properly from S3
                if composite_revision and stored_revision and composite_revision != stored_revision:
                    self.logger.debug(
                        f"Content change detected: {normalized_key} - externalRevisionId changed from {stored_revision} to {composite_revision}"
                    )
                elif not composite_revision or not stored_revision:
                    if not current_etag:
                        self.logger.warning(
                            f"Current ETag missing for {normalized_key}, processing record"
                        )
                    if not stored_revision:
                        self.logger.debug(
                            f"Stored revision missing for {normalized_key}, processing record"
                        )
            elif is_file:
                # A folder is its key alone: no content to follow, and a marker's record id is
                # not its key, so a presence check of that id would not find the marker.
                existing_record = await file_record_by_revision(
                    self.data_entities_processor, self.connector_id, composite_revision
                )
                if existing_record and (
                    existing_record.id in self._moved_record_ids.get(bucket_name, {}) or await self._still_in_bucket(existing_record)
                ):
                    self.logger.debug(
                        f"New document: {normalized_key} is a copy of {existing_record.external_record_id}, not a move"
                    )
                    existing_record = None

                if existing_record:
                    # Same composite can only match same key; if path differs it's a move/rename (key changed, etag same)
                    if existing_record.external_record_id != external_record_id:
                        self._moved_record_ids.setdefault(bucket_name, {})[existing_record.id] = existing_record.external_record_id
                        self.logger.debug(
                            f"Move/rename detected: {normalized_key} - file moved from {existing_record.external_record_id} to {external_record_id}"
                        )
                else:
                    self.logger.debug(f"New document: {normalized_key}")

            # Prepare record data: all items are RecordType.FILE; folders have is_file=False
            record_type = RecordType.FILE

            extension = get_file_extension(normalized_key) if is_file else None
            mime_type = get_mimetype_for_s3(normalized_key, is_folder=is_folder)

            if is_folder:
                parent_path = (folders_above(folder_path) or [None])[-1]
            else:
                parent_path = get_parent_path_from_key(normalized_key)
            parent_external_id = (f"{bucket_name}/{parent_path}" if parent_path else None)
            parent_record_type = RecordType.FILE if parent_path else None
            # Root-level items: parent must be null, not the bucket
            if parent_external_id == bucket_name:
                parent_external_id = None
                parent_record_type = None

            web_url = self._generate_web_url(bucket_name, normalized_key)

            record_id = existing_record.id if existing_record else str(uuid.uuid4())

            if is_folder:
                record_name = folder_record_name(folder_path)
            else:
                record_name = normalized_key.rstrip("/").split("/")[-1] or normalized_key.rstrip("/")

            file_record = FileRecord(
                id=record_id,
                record_name=record_name,
                record_type=record_type,
                record_group_type=RecordGroupType.BUCKET.value,
                external_record_group_id=bucket_name,
                external_record_id=external_record_id,
                external_revision_id=composite_revision,
                # The processor bumps the stored version only when the revision changed;
                # a version set here would rise on every re-sent unchanged object.
                version=0,
                origin=OriginTypes.CONNECTOR.value,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                source_created_at=existing_record.source_created_at if existing_record else timestamp_ms,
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
                etag=current_etag,
            )

            # Root-level items: do not link to the bucket as a parent
            if (
                file_record.parent_external_record_id
                and file_record.external_record_group_id
                and file_record.parent_external_record_id == file_record.external_record_group_id
            ):
                file_record.parent_external_record_id = None
                file_record.parent_record_type = None

            if (
                hasattr(self, 'indexing_filters')
                and self.indexing_filters
                and not self.indexing_filters.is_enabled(IndexingFilterKey.FILES, default=True)
            ):
                file_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            permissions = await self._create_s3_permissions(bucket_name, key)

            return file_record, permissions

        except Exception as e:
            log_skipped_part(self.logger, e, f"Error processing S3 object: {e}")
            return None, []

    async def _still_in_bucket(self, record: Record) -> bool:
        """Whether ``record``'s object is still listed. A check that fails counts as yes:
        taking a copy for a move would lose the original's record."""
        bucket_name = record.external_record_group_id
        key = path_in_container(bucket_name, record.external_record_id)
        if not bucket_name or not key:
            return True
        try:
            async with self._paced():
                response = await self.data_source.head_object(Bucket=bucket_name, Key=key)
        except Exception as e:
            self.logger.warning(f"Could not check whether {bucket_name}/{key} still exists: {e}")
            return True
        if response.success:
            return True
        if getattr(response, "status_code", None) == HttpStatusCode.NOT_FOUND.value:
            return False
        self.logger.warning(f"Could not check whether {bucket_name}/{key} still exists: {response.error}")
        return True

    async def _create_s3_permissions(
        self, bucket_name: str, key: str
    ) -> list[Permission]:
        """Objects inherit their parent folder or the bucket. No permission edges."""
        return []

    async def _load_creator(self) -> User:
        """The personal connector's creator. Raises if the lookup fails or finds no user with an email."""
        if self._creator is None:
            user = (
                await self.data_entities_processor.get_user_by_user_id(
                    self.created_by, raise_on_error=True, org_id=self.data_entities_processor.org_id
                )
                if self.created_by else None
            )
            if not user or not getattr(user, "email", None):
                raise LookupError(f"Creator {self.created_by!r} of connector {self.connector_id} not found or has no email")
            self._creator = user
        return self._creator

    full_sync_deletes_unseen = True

    def full_sync_coverage(self) -> FullSyncCoverage:
        """A bucket not listed to the end was not seen in full, so nothing is unlinked after this sync."""
        if self._read_no_bucket:
            return FullSyncCoverage(complete=False, lists_everything=False)
        return FullSyncCoverage(complete=not self._skipped_part_of_a_bucket)

    async def _creator_or_raise(self) -> User:
        """The creator, or a notification and the error: a run that ends normally would count as a full sync."""
        try:
            return await self._load_creator()
        except Exception:
            await self.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR,
                title=self._notification_title("Sync stopped"),
                message="The owner of this personal connector could not be looked up, so nothing was synced. "
                "Existing access is unchanged. The next sync tries again.",
                severity=NotificationSeverity.ERROR,
            )
            raise

    async def test_connection_and_access(self) -> bool:
        """Check that the key can list and read the buckets the sync uses."""
        if not self.data_source:
            return False
        try:
            async with self._shared_client():
                problem = await self._access_problem()
        except Exception as e:
            log_failure(
                self.logger, "connector.connection_test_failed", e, include_error_text=False,
                connector_id=self.connector_id,
            )
            reason = f"could not check access ({type(e).__name__}). Check the credentials, region and endpoint."
            await self.notify(
                type=NotificationType.CONNECTOR_AUTH_ERROR,
                severity=NotificationSeverity.ERROR,
                title=self._notification_title("Connection test failed"),
                message=reason,
            )
            # False would show only a generic "verify your credentials"; the reason is the useful part.
            raise ConnectorInitError(f"{self.display_name}: {reason}") from e
        if problem is None:
            self.logger.info(f"{self.connector_name.value} connection test successful.")
            return True
        log_event(
            self.logger, "connector.connection_test_failed", level=logging.ERROR,
            connector_id=self.connector_id, error_code=problem.code,
        )
        await self.notify(
            type=NotificationType.CONNECTOR_AUTH_ERROR,
            severity=NotificationSeverity.ERROR,
            title=self._notification_title("Connection test failed"),
            message=problem,
        )
        raise ConnectorInitError(f"{self.display_name}: {problem}")

    async def _access_problem(self) -> _AccessProblem | None:
        """Why the key cannot sync, or None.

        At least one bucket the sync uses must be readable. An unreadable selected bucket
        next to readable ones only warns: this test also runs when the connector is rebuilt,
        and one bucket losing access must not stop the sync of the others. The same holds for
        the folders chosen in a bucket: a policy often grants s3:GetObject per folder.

        The checks that raised unexpectedly and were skipped are logged once, whatever the way out of the test, before the warning that
        names their bucket. The exception the test raises is the one the connection test logs; every other raised check is logged here.
        """
        raised: list[tuple[str, BaseException]] = []
        try:
            problem = await self._probe_access(raised)
        except Exception as e:
            # The exception on its way out is logged once by the connection test; the other checks that raised would be lost.
            self._log_raised_checks([(b, x) for b, x in raised if x is not e])
            raise
        self._log_raised_checks(raised)
        return problem

    async def _probe_access(self, raised: list[tuple[str, BaseException]]) -> _AccessProblem | None:
        """``_access_problem`` without the logging of the skipped checks, which are appended to ``raised`` as the checks go."""
        selected = [self.bucket_name] if self.bucket_name else included_names(self.sync_filters, "buckets")
        # Listed as the sync lists: a policy may allow s3:ListBucket only under an s3:prefix condition.
        prefixes = FolderScope.from_filters(self.sync_filters).list_prefixes
        if selected:
            semaphore = asyncio.Semaphore(self.bucket_concurrency)

            async def probe(bucket_name: str) -> tuple[_AccessProblem | None, dict[str, str]]:
                async with semaphore:
                    return await self._bucket_folders_problem(bucket_name, prefixes, raised)

            # A key scoped to named buckets may lack s3:ListAllMyBuckets; sync does not need it then.
            results = await asyncio.gather(*(probe(b) for b in selected))
            problems = [problem for problem, _ in results if problem]
            if len(problems) == len(selected):
                if all(p.raised is not None for p in problems):
                    raise problems[0].raised      # every check raised: the connection test reports it, as it always did
                return _AccessProblem(" ".join(problems), problems[0].code)
            self._log_raised_checks(raised)
            await self._warn_unreadable(
                {b: problem.codes for b, (problem, _) in zip(selected, results) if problem},
                {label: codes for _, partial in results for label, codes in partial.items()},
            )
            return None
        response = await self._list_all_buckets()
        if not response.success:
            hint = (
                " The key needs s3:ListAllMyBuckets, or name the buckets in the Bucket Names filter."
                if _response_code(response) == _ACCESS_DENIED else ""
            )
            return _AccessProblem(f"Could not list buckets {_reason(response)}.{hint}", _response_code(response))
        problems: dict[str, _AccessProblem] = {}
        raised_in_a_row = 0
        for bucket in response.data["Buckets"]:
            name = bucket.get("Name")
            if not name or not name_passes_filter(self.sync_filters, "buckets", name):
                continue
            problem, partial = await self._bucket_folders_problem(name, prefixes, raised)
            if problem is not None and problem.raised is not None:
                raised_in_a_row += 1
                if raised_in_a_row >= _MAX_RAISED_CHECKS_IN_A_ROW:
                    # Raises that keep coming are not one bucket's trouble: stop, as the check stops at the first readable bucket.
                    raise problem.raised
            else:
                raised_in_a_row = 0
            if problem is None:
                # Stops at the first readable bucket: probing every bucket of a large account would make each
                # connection test as slow as a listing of all of them. The sync reports the buckets not probed.
                self._log_raised_checks(raised)
                await self._warn_unreadable({b: p.codes for b, p in problems.items()}, partial)
                return None
            problems[name] = problem
        if not problems:
            return None
        first = next(iter(problems.values()))
        if all(p.raised is not None for p in problems.values()):
            raise first.raised          # every check raised: the connection test reports it, as it always did
        return _AccessProblem(
            f"{first} None of the {len(problems)} listed bucket(s) could be read.",
            first.code,
        )

    async def _warn_unreadable(self, buckets: dict[str, tuple[str, ...]], folders: dict[str, tuple[str, ...]]) -> None:
        """One warning for the buckets and chosen folders the key cannot read, next to readable ones.

        Both map a name ("bucket" or "bucket/folder/") to the store's error codes, one for each way it was skipped; no other text is
        shown. The hint follows the cause: a grant only for AccessDenied, a name check for a missing bucket, a look at the log for a
        check that failed unexpectedly, and "the next sync retries" for any other code (a throttle, a skewed clock, an expired token).
        """
        if not buckets and not folders:
            return
        what = "buckets" if buckets else "folders"
        skipped = {**buckets, **folders}
        for name, codes in sorted(skipped.items()):
            for code in codes:
                log_event(
                    self.logger, "connector.bucket_skipped", level=logging.WARNING,
                    connector_id=self.connector_id, bucket=name, reason=_skip_reason(code), error_code=code,
                )
        reasons = {_skip_reason(c) for codes in skipped.values() for c in codes}
        hints = []
        if "not_found" in reasons:
            missing = sorted(n for n, codes in skipped.items() if any(c in _NOT_FOUND_CODES for c in codes))
            hints.append(f"Check the name of the missing one(s) ({', '.join(missing)}).")
        if "access_denied" in reasons:
            hints.append(self.access_grant_hint)
        if "not_listed" in reasons:
            unlisted = sorted(n for n, codes in skipped.items() if any(_skip_reason(c) == "not_listed" for c in codes))
            hints.append(f"{', '.join(unlisted)} could not be listed; the next sync tries again.")
        if "check_failed" in reasons:
            failed = sorted(n for n, codes in skipped.items() if _CHECK_FAILED in codes)
            hints.append(f"The check of {', '.join(failed)} failed unexpectedly (see the connector log); the next sync checks it again.")
        shown = ", ".join(f"{n} ({', '.join(codes)})" for n, codes in sorted(skipped.items()))
        await self.notify(
            type=NotificationType.CONNECTOR_AUTH_ERROR if reasons & {"access_denied", "not_found"}
            else NotificationType.CONNECTOR_SYNC_ERROR,
            severity=NotificationSeverity.WARNING,
            title=self._notification_title(f"Some {what} cannot be read"),
            message=f"Skipped, the key cannot read: {shown}. "
            + " ".join(hints),
        )

    async def _bucket_folders_problem(
        self, bucket_name: str, prefixes: list[str], raised: list[tuple[str, BaseException]],
    ) -> tuple[_AccessProblem | None, dict[str, tuple[str, ...]]]:
        """Why the key can read none of the chosen folders of the bucket (or None), and the folders it cannot read."""
        found = {p: await self._checked_access_problem(bucket_name, p, raised) for p in prefixes}
        problems = {p: v for p, v in found.items() if v}
        if len(problems) == len(prefixes):
            # A refusal is named first whatever the folder order, as the sync names it: it is the cause a grant fixes.
            first = min(problems.values(), key=lambda problem: problem.code != _ACCESS_DENIED)
            every_raised = all(v.raised is not None for v in problems.values())
            codes = tuple(dict.fromkeys(
                code for v in sorted(problems.values(), key=lambda v: v.code != _ACCESS_DENIED) for code in v.codes
            ))
            return _AccessProblem(
                " ".join(problems.values()), first.code,
                next(iter(problems.values())).raised if every_raised else None, codes,
            ), {}
        return None, {f"{bucket_name}/{p}" if p else bucket_name: v.codes for p, v in problems.items()}

    async def _checked_access_problem(
        self, bucket_name: str, prefix: str, raised: list[tuple[str, BaseException]],
    ) -> _AccessProblem | None:
        """``_bucket_access_problem``, with an unexpected raise in one bucket's check taken for that bucket's problem.

        A check that cannot reach the store comes back as a failed response, which the access test already skips as one unreadable
        bucket. What can still raise is a malformed answer or a bug of ours. That must not fail the whole init when other chosen buckets
        are readable: the bucket is named in the access test's warning and the others go on. The exception is kept on the problem, so a
        test in which every check raised still raises it, and is appended to ``raised``, which ``_access_problem`` logs once on the way out."""
        try:
            return await self._bucket_access_problem(bucket_name, prefix)
        except Exception as e:
            where = f"folder '{prefix}' of bucket '{bucket_name}'" if prefix else f"bucket '{bucket_name}'"
            raised.append((bucket_name, e))
            return _AccessProblem(f"Could not check {where} ({type(e).__name__}).", _CHECK_FAILED, e)

    def _log_raised_checks(self, raised: list[tuple[str, BaseException]]) -> None:
        """One line for each check that raised and was skipped: a bug of ours at ERROR with its frames, as for any part of a sync
        that fails while the run goes on; any other raise at WARNING. The text of the error is left out."""
        entries = list(raised)
        raised.clear()      # logged: the way out of the test does not log it again
        for bucket_name, exc in entries:
            log_failure(
                self.logger, "connector.bucket_access_check_failed", exc, level=skipped_part_level(exc), include_error_text=False,
                connector_id=self.connector_id, bucket=bucket_name,
            )

    async def _bucket_access_problem(self, bucket_name: str, prefix: str = "") -> _AccessProblem | None:
        """Why the key cannot list or read objects under ``prefix`` in the bucket, or None."""
        where = f"folder '{prefix}' of bucket '{bucket_name}'" if prefix else f"bucket '{bucket_name}'"
        async with self._paced():
            listing = await self.data_source.list_objects_v2(Bucket=bucket_name, MaxKeys=1, Prefix=prefix or None)
        if not listing.success:
            code = _response_code(listing)
            hint = " The key needs s3:ListBucket on the bucket." if code == _ACCESS_DENIED else ""
            return _AccessProblem(f"Could not list objects in {where} {_reason(listing)}.{hint}", code)
        contents = (listing.data or {}).get("Contents") or []
        if not contents:
            return None
        async with self._paced():
            head = await self.data_source.head_object(Bucket=bucket_name, Key=contents[0].get("Key"))
        if not head.success:
            code = _response_code(head, _OBJECT_STATUS_CODES)
            hint = ""
            if code == _ACCESS_DENIED:
                hint = " The key needs s3:GetObject on the objects."
                if not prefix:
                    hint += " If it may read only some folders, choose those in the Folders filter."
            return _AccessProblem(f"Could not read objects in {where} {_reason(head, _OBJECT_STATUS_CODES)}.{hint}", code)
        return None

    async def get_signed_url(self, record: Record) -> str | None:
        """Generate a presigned URL for an S3 object."""
        if not self.data_source:
            raise connector_not_ready(self.display_name)
        try:
            bucket_name = record.external_record_group_id
            if not bucket_name:
                self.logger.warning(f"No bucket name found for record: {record.id}")
                raise not_downloadable(
                    "This item is missing the bucket it belongs to and cannot be downloaded.",
                    connector=self.display_name,
                )

            external_record_id = record.external_record_id
            if not external_record_id:
                self.logger.warning(f"No external_record_id found for record: {record.id}")
                raise not_downloadable(
                    "This item is missing its object key and cannot be downloaded.",
                    connector=self.display_name,
                )

            if external_record_id.startswith(f"{bucket_name}/"):
                key = external_record_id[len(f"{bucket_name}/"):]
            else:
                key = external_record_id.lstrip("/")
            # Sync stores the key as listed (botocore decodes it), so decoding it again names another object.

            bucket_region = await self._get_bucket_region(bucket_name)

            self.logger.debug(
                f"Generating presigned URL - Bucket: {bucket_name}, "
                f"Region: {bucket_region}, Key: {key}, Record ID: {record.id}"
            )

            response = await self.data_source.generate_presigned_url(
                ClientMethod="get_object",
                Params={"Bucket": bucket_name, "Key": key},
                ExpiresIn=PRESIGNED_URL_EXPIRY_SECONDS,
                region_name=bucket_region
            )

            if response.success:
                return response.data

            error_msg = response.error or "Unknown error"
            # The status comes off the botocore error. The error text is built
            # from the source's own strings, so matching phrases in it would let
            # a bucket or key name pick the status the user sees.
            source_status = getattr(response, "status_code", None)
            self.logger.error(
                f"❌ FAILED: Failed to generate presigned URL (status {source_status}). "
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
        """Stream S3 object content."""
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
            fallback_filename=f"record_{record.id}",
        )


    async def cleanup(self) -> None:
        """Clean up resources used by the connector."""
        self.logger.info(f"Cleaning up {self.connector_name.value} connector resources.")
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
            return await self._get_bucket_options(page, limit, search, cursor)
        else:
            raise ValueError(f"Unsupported filter key: {filter_key}")

    async def _get_bucket_options(
        self,
        page: int,
        limit: int,
        search: str | None,
        cursor: str | None = None,
    ) -> FilterOptionsResponse:
        """One page of buckets, filtered by the store (name starts with ``search``) and paged with its token."""
        def failure(message: str) -> FilterOptionsResponse:
            return FilterOptionsResponse(
                success=False, options=[], page=page, limit=limit, has_more=False, message=message
            )

        try:
            if not self.data_source:
                return failure(f"{self.connector_name.value} connector is not initialized")
            async with self._paced():
                response = await self.data_source.list_buckets(
                    MaxBuckets=limit, ContinuationToken=cursor or None, Prefix=search or None
                )
            if not response.success:
                return failure(f"Failed to list buckets {_reason(response)}")
            data = response.data
            # An account without buckets answers {"Buckets": []}; no "Buckets" key is a broken answer.
            if not isinstance(data, dict) or "Buckets" not in data:
                return failure("Failed to list buckets: the response has no bucket list")
            names = [b["Name"] for b in data["Buckets"] or [] if b.get("Name")]
            token = data.get("ContinuationToken")
            if search:
                # A store that ignores Prefix (MinIO) answers with every bucket.
                names = [n for n in names if n.startswith(search)]
            if not token and len(names) > limit:
                # A store that ignores MaxBuckets (MinIO) answers with every bucket; page them here.
                start = (page - 1) * limit
                return FilterOptionsResponse(
                    success=True,
                    options=[FilterOption(id=n, label=n) for n in names[start:start + limit]],
                    page=page,
                    limit=limit,
                    has_more=start + limit < len(names),
                )
            return FilterOptionsResponse(
                success=True,
                options=[FilterOption(id=n, label=n) for n in names],
                page=page,
                limit=limit,
                has_more=bool(token),
                cursor=token,
            )
        except Exception as e:
            self.logger.error(f"Error getting bucket options: {e}", exc_info=True)
            return failure(f"Error: {str(e)}")

    def handle_webhook_notification(self, notification: dict) -> None:
        """Handle webhook notifications from the source."""
        raise NotImplementedError("This method is not supported")

    async def reindex_records(self, record_results: list[Record]) -> None:
        """Reindex records by checking for updates at source and publishing reindex events."""
        try:
            if not record_results:
                self.logger.debug("No records to reindex")
                return

            self.logger.debug(f"Starting reindex for {len(record_results)} {self.connector_name.value} records")

            if not self.data_source:
                self.logger.error(f"{self.connector_name.value} connector is not initialized.")
                raise Exception(f"{self.connector_name.value} connector is not initialized.")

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
                except _ObjectGone as gone:
                    # Indexing could only fail to fetch it; the next sync's listing removes the record.
                    if record.mime_type != MimeTypes.FOLDER.value:
                        self.logger.debug(f"Not reindexing record {record.id}: {gone} is no longer in the bucket")
                    continue
                except Exception as e:
                    log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
                    continue

            if updated_records:
                await self.data_entities_processor.on_new_records(updated_records)
                self.logger.debug(f"Updated {len(updated_records)} records in DB")

            if non_updated_records:
                await self.data_entities_processor.reindex_existing_records(non_updated_records)
                self.logger.debug(f"Published reindex events for {len(non_updated_records)} records with unchanged external_revision_id")

        except Exception as e:
            self.logger.error(f"Error during {self.connector_name.value} reindex: {e}", exc_info=True)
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

            async with self._paced():
                response = await self.data_source.head_object(Bucket=bucket_name, Key=normalized_key)

            if not response.success:
                status = getattr(response, "status_code", None)
                if status == HttpStatusCode.NOT_FOUND.value:
                    raise _ObjectGone(f"{bucket_name}/{normalized_key}")
                # Not proof of anything: reindex what is stored, and indexing reports the fetch.
                self.logger.warning(
                    f"Could not check {bucket_name}/{normalized_key} for record {record.id} (status {status}): "
                    f"{response.error}"
                )
                return None

            obj_metadata = response.data
            if not obj_metadata:
                return None

            current_etag = obj_metadata.get("ETag", "").strip('"')
            composite_revision = make_s3_composite_revision(bucket_name, normalized_key, current_etag or None)
            stored_revision = record.external_revision_id

            if composite_revision and stored_revision and composite_revision == stored_revision:
                self.logger.debug(f"Record {record.id}: external_revision_id unchanged ({composite_revision})")
                return None

            self.logger.debug(f"Record {record.id}: external_revision_id changed from {stored_revision} to {composite_revision}")

            last_modified = obj_metadata.get("LastModified")
            if last_modified:
                timestamp_ms = _s3_last_modified_to_epoch_ms(last_modified)
            else:
                timestamp_ms = get_epoch_timestamp_in_ms()

            is_folder = normalized_key.endswith("/")
            is_file = not is_folder

            extension = get_file_extension(normalized_key) if is_file else None
            mime_type = get_mimetype_for_s3(normalized_key, is_folder=is_folder)

            parent_path = get_parent_path_from_key(normalized_key)
            parent_external_id = (f"{bucket_name}/{parent_path}" if parent_path else None)
            parent_record_type = RecordType.FILE if parent_path else None
            # Root-level items: parent must be null, not the bucket
            if parent_external_id == bucket_name:
                parent_external_id = None
                parent_record_type = None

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
                external_revision_id=composite_revision,
                version=0,
                origin=OriginTypes.CONNECTOR.value,
                connector_name=self.connector_name,
                connector_id=self.connector_id,
                source_created_at=record.source_created_at,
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
                etag=current_etag,
            )

            # Root-level items: do not link to the bucket as a parent
            if (
                updated_record.parent_external_record_id
                and updated_record.external_record_group_id
                and updated_record.parent_external_record_id == updated_record.external_record_group_id
            ):
                updated_record.parent_external_record_id = None
                updated_record.parent_record_type = None

            if (
                hasattr(self, 'indexing_filters')
                and self.indexing_filters
                and not self.indexing_filters.is_enabled(IndexingFilterKey.FILES, default=True)
            ):
                updated_record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value

            permissions = await self._create_s3_permissions(bucket_name, normalized_key)

            return updated_record, permissions

        except _ObjectGone:
            raise
        except Exception as e:
            log_skipped_part(self.logger, e, f"Error checking record {record.id} at source: {e}")
            return None

    async def run_incremental_sync(self) -> None:
        """Run an incremental synchronization from buckets."""
        async with self._shared_client():
            await self._run_incremental_sync()

    async def _run_incremental_sync(self) -> None:
        self.logger.info(f"Starting {self.connector_name.value} incremental sync.")

        if not self.data_source:
            raise ConnectionError(f"{self.connector_name.value} connector is not initialized.")

        # Per run, as in run_sync: a folder removed between runs must be re-created.
        self._start_run(full=False)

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
            buckets_to_sync = await self._unfiltered_bucket_names(await self._list_buckets_or_raise(), sync_filters)

        if not buckets_to_sync:
            self.logger.warning("No buckets to sync")
            return

        self.logger.info(f"Fetching regions for {len(buckets_to_sync)} bucket(s)...")
        for bucket_name in buckets_to_sync:
            if bucket_name:
                await self._get_bucket_region(bucket_name)

        await self._sync_buckets(buckets_to_sync)
        await self._report_bucket_problems(
            [b for b in buckets_to_sync if b], chosen=bool(self.bucket_name or selected_buckets)
        )

        self.logger.info(f"{self.connector_name.value} incremental sync completed.")
